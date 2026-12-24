# SPDX-License-Identifier: AGPL-3.0-only
"""Stable ids across model changes (stage plan 8a.2): the ledger and the additive check.

An element's id is the order in which it first appears in the model document, and cubes and
dimensions are numbered by position (attribute ones after the model's). Ids key the engine's
data files, its commit log, history and patterns, so one added element would renumber what
follows. A compile given a ledger (the names, in id order, of the model compiled before) keeps
those names at their ids and appends new names in document order; without one, ids are as
before. An additive change only appends, so an id valid at one version stays valid at every
later one, and data and log records never need translating.

The additive check compares the model compiled before with the new one, by name, and lists
every change that could move or lose a committed number. Those come with 8b."""

from __future__ import annotations

from typing import Dict, List, Mapping, Tuple

from .errors import StructureError
from .model import Cube, Dimension, is_system_name, normalise

Ledger = Mapping[str, object]


def ledger_of(engine_model: Mapping[str, object]) -> dict:
    """The ledger of a compiled model: an engine directory's model.json (export_model)."""
    return {"dimensions": [{"name": d["name"], "elements": [e["name"] for e in d["elements"]]} for d in engine_model["dims"]],
            "cubes": [c["name"] for c in engine_model["cubes"]]}


def ledger_of_model(model) -> dict:
    """The ledger of a model as the reference holds it (the same as ledger_of its export)."""
    return {"dimensions": [{"name": d.name, "elements": [e.name for e in d.elements]} for d in model.dimensions.values()],
            "cubes": list(model.cubes)}


def _reorder(items: Dict[str, object], names: List[str], what: str) -> Dict[str, object]:
    by_norm = {normalise(k): k for k in items}
    out: Dict[str, object] = {}
    for name in names:
        key = by_norm.get(normalise(name))
        if key is None:
            raise ValueError(f"the ledger's {what} '{name}' is not in the model (the additive check should have refused this)")
        out[key] = items[key]
    for key, value in items.items():
        out.setdefault(key, value)
    return out


def _renumber(dim: Dimension, names: List[str]) -> "Dict[int, int] | None":
    """Give the ledger's elements their ids, then the rest in id order. The old-to-new id map,
    or None when nothing moves."""
    order: List[int] = []
    by_name = _names(dim)
    for name in names:
        eid = by_name.get(normalise(name))
        if eid is None:
            raise ValueError(f"the ledger's element '{name}' is not in '{dim.name}' (the additive check should have refused this)")
        order.append(eid)
    listed = set(order)
    order += [e.id for e in dim.elements if e.id not in listed]
    if order == list(range(len(order))):
        return None
    new_id = {old: new for new, old in enumerate(order)}
    dim.elements = [dim.elements[old] for old in order]
    for e in dim.elements:
        e.id = new_id[e.id]
        e.children = [(new_id[c], w) for c, w in e.children]
        e.parents = [(new_id[p], w) for p, w in e.parents]
    dim.hierarchies = {h: new_id[r] for h, r in dim.hierarchies.items()}
    dim._by_name = {k: new_id[v] for k, v in dim._by_name.items()}
    dim._deleted = {k: new_id[v] for k, v in dim._deleted.items()}
    if dim.default is not None:
        dim.default = new_id[dim.default]
    dim.attr_aliases = {k: new_id[v] for k, v in dim.attr_aliases.items()}
    dim.alias_values = {new_id[k]: v for k, v in dim.alias_values.items()}
    dim._ancestors = None
    dim._cache_leaves, dim._cache_leafset, dim._cache_desc = {}, {}, {}
    return new_id


def apply_ledger(dims: Dict[str, Dimension], cubes: Dict[str, Cube], attribute_data: Dict[str, dict],
                 ledger: Ledger) -> Tuple[Dict[str, Dimension], Dict[str, Cube], Dict[str, dict]]:
    """Dimensions, cubes and element ids in ledger order, new ones after (Model.from_dict, after
    the attribute cubes are generated and before anything else holds an id)."""
    specs = list(ledger.get("dimensions", []))  # type: ignore[union-attr]
    dims = _reorder(dims, [s["name"] for s in specs], "dimension")  # type: ignore[assignment]
    from .model import input_cube_name  # local import avoids a cycle

    # A companion of held inputs (4b.2c) is made again by compile_rules, at the end, from the rules.
    companions = {normalise(input_cube_name(n)) for n in cubes}
    cubes = _reorder(cubes, [n for n in ledger.get("cubes", []) if normalise(n) not in companions], "cube")  # type: ignore[assignment,arg-type,union-attr]
    by_norm = {normalise(n): d for n, d in dims.items()}
    for spec in specs:
        dim = by_norm[normalise(spec["name"])]
        new_id = _renumber(dim, list(spec["elements"]))
        if new_id is None:
            continue
        for cname, values in attribute_data.items():
            at = [p for p, d in enumerate(cubes[cname].dims) if d is dim]
            if at:
                attribute_data[cname] = {tuple(new_id[e] if p in at else e for p, e in enumerate(k)): v for k, v in values.items()}
    return dims, cubes, attribute_data


# ----- the additive check ------------------------------------------------------------------------

def _names(dim: Dimension) -> Dict[str, int]:
    """Element ids by normalised name only: an alias is not the element it names here, so a
    rename that keeps the old name as an alias still counts as removing an element."""
    return {normalise(e.name): e.id for e in dim.elements}


def _existing_below(dim: Dimension, eid: int, is_old) -> List[int]:
    """The existing elements a new element brings with it: met below `eid` through new elements
    only. What sits under an existing element stays where it was, so the walk stops there."""
    out: List[int] = []
    seen = {eid}
    stack = [c for c, _ in reversed(dim.elements[eid].children)]
    while stack:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        if is_old(dim.elements[x].name):
            out.append(x)
            continue
        stack.extend(c for c, _ in reversed(dim.elements[x].children))
    return out


def _w(w) -> str:
    return str(w)


def _type(t) -> str:
    return "untyped" if t is None else str(t)


def moved_elements(ops) -> set:
    """(dimension, element) pairs, normalised, that move_element operations move (8b)."""
    return {(normalise(op["dimension"]), normalise(op["element"])) for op in ops or [] if op.get("op") == "move_element"}


def structure_changes(old, new, renames=None, moves=None, types=None, grown=None, reshaped=None) -> List[str]:
    """The changes from model `old` to model `new` that are not additive, in a fixed order: by
    dimension, element and cube as `old` lists them. Empty when every committed input keeps its
    cell and its value. `renames` (8b.1) gives old names their new ones, so a rename is not a
    removal; `moves` (8b, moved_elements) are elements whose parents and weights may change;
    `reshaped` (Dec 6, restructure_cube) are cubes whose dimensions may change, each added or
    removed dimension moving the cells by its added_at element."""
    from .renames import NONE
    r = renames or NONE
    moved = moves or set()
    typed_elements, typed_cubes = types or (set(), set())  # 8b.2: set_metadata type changes (structure.retyped)

    def is_retyped(dname: str, name: str) -> bool:
        return any((normalise(d), normalise(n)) in typed_elements for d in (dname, r.dimension(dname)) for n in (name, r.element(dname, name)))

    def is_moved(dname: str, name: str) -> bool:
        # Dec 10: by the name it had when moved, as well (moved, then renamed in one sandbox)
        names = (name, r.element(dname, name), r.element(r.dimension(dname), name, back=True))
        return any((normalise(d), normalise(n)) in moved for d in (dname, r.dimension(dname)) for n in names)

    def gone(od, nd, name: str) -> bool:  # 8b: deleted before or after: its places are free to change
        i, j = od.id_of(name), nd.id_of(r.element(od.name, name))
        return (i is not None and od.elements[i].deleted) or (j is not None and nd.elements[j].deleted)

    out: List[str] = []
    new_dims = {normalise(n): d for n, d in new.dimensions.items()}
    for dname, od in old.dimensions.items():
        if is_system_name(dname):
            continue  # attribute dimensions follow their dimension's attributes, checked below
        nd = new_dims.get(normalise(r.dimension(dname)))
        if nd is None:
            out.append(f"Dimension '{dname}' was removed.")
            continue
        for h, root in od.hierarchies.items():
            if h not in nd.hierarchies and not gone(od, nd, od.elements[root].name):  # 8b: its top was deleted
                out.append(f"Hierarchy '{h}' of '{dname}' was removed.")
        old_names, new_names = {normalise(r.element(dname, n)): i for n, i in ((e.name, e.id) for e in od.elements)}, _names(nd)
        for oe in od.elements:
            if normalise(r.element(dname, oe.name)) not in new_names:
                out.append(f"Element '{oe.name}' of '{dname}' was removed.")
                continue
            ne = nd.elements[new_names[normalise(r.element(dname, oe.name))]]
            if oe.deleted or ne.deleted:  # 8b: delete_element cleared its cells; a restore brings it back where it was
                continue
            if _type(oe.numeric_type) != _type(ne.numeric_type) and not is_retyped(dname, oe.name):
                out.append(f"Element '{oe.name}' of '{dname}' changed type from {_type(oe.numeric_type)} to {_type(ne.numeric_type)}.")
            new_children = {normalise(nd.elements[c].name): (nd.elements[c].name, w) for c, w in ne.children}
            if not oe.is_leaf and not ne.children and not all(gone(od, nd, od.elements[c].name) or is_moved(dname, od.elements[c].name)
                                                              for c, _ in oe.children):
                out.append(f"Total '{oe.name}' of '{dname}' became a leaf (it has no children left).")
                continue
            if oe.is_leaf:
                if (normalise(dname), normalise(oe.name)) in (grown or set()):  # 8b.2: add_elements made it a total; _grow moved its inputs
                    continue
                if ne.children and not all(gone(od, nd, nd.elements[c].name) for c, _ in ne.children):  # 8b: a restore brings them back
                    names = ", ".join(f"'{n}'" for n, _ in new_children.values())
                    out.append(f"Leaf '{oe.name}' of '{dname}' became a total (of {names}).")
                continue
            for c, w in oe.children:
                cname = od.elements[c].name
                got = new_children.pop(normalise(r.element(dname, cname)), None)
                if is_moved(dname, cname) or gone(od, nd, cname):
                    continue
                if got is None:
                    out.append(f"'{cname}' is no longer under '{oe.name}' in '{dname}'.")
                elif got[1] != w:
                    out.append(f"The weight of '{cname}' under '{oe.name}' in '{dname}' changed from {_w(w)} to {_w(got[1])}.")
            for name, _ in new_children.values():
                if normalise(name) in old_names:
                    if is_moved(dname, name) or gone(od, nd, name):
                        continue
                    out.append(f"Existing element '{name}' was placed under existing total '{oe.name}' in '{dname}'.")
                    continue
                # a new total may bring existing elements with it
                for x in _existing_below(nd, new_names[normalise(name)], lambda n: normalise(n) in old_names):
                    if not is_moved(dname, nd.elements[x].name) and not gone(od, nd, nd.elements[x].name):
                        out.append(f"Existing element '{nd.elements[x].name}' was placed under existing total '{oe.name}' in '{dname}' "
                                   f"(through new element '{name}').")
        new_attrs = {normalise(a): (a, k, t) for a, (k, t) in nd.attribute_defs.items()}
        for a, (kind, t) in od.attribute_defs.items():
            got = new_attrs.get(normalise(r.attribute(dname, a)))
            if got is None:
                out.append(f"Attribute '{a}' of '{dname}' was removed.")
            elif (got[1], str(got[2])) != (kind, str(t)):
                out.append(f"Attribute '{a}' of '{dname}' changed from {kind} {t} to {got[1]} {got[2]}.")
    new_cubes = {normalise(n): c for n, c in new.cubes.items()}
    for cname, oc in old.cubes.items():
        if oc.kind != "model":
            continue
        nc = new_cubes.get(normalise(r.cube(cname)))
        if nc is None:
            out.append(f"Cube '{cname}' was removed.")
            continue
        was = [d.name for d in oc.dims]
        now = [d.name for d in nc.dims]
        reshape = any(normalise(x) in (reshaped or set()) for x in (cname, r.cube(cname)))
        if [normalise(r.dimension(n)) for n in was] != [normalise(n) for n in now]:
            if not reshape:
                out.append(f"Cube '{cname}' now has dimensions {', '.join(now)} (was {', '.join(was)}).")
                continue
        retyped_cube = normalise(cname) in typed_cubes or normalise(r.cube(cname)) in typed_cubes
        type_names = lambda c: [normalise(c.dims[p].name) for p in c.type_dimensions]  # noqa: E731
        if (type_names(oc) != type_names(nc) if reshape else oc.type_dimensions != nc.type_dimensions) and not retyped_cube:
            show = lambda c: ", ".join(c.dims[p].name for p in c.type_dimensions) or "none"  # noqa: E731
            out.append(f"Cube '{cname}' now has type dimensions {show(nc)} (was {show(oc)}).")
        if str(oc.default_type) != str(nc.default_type) and not retyped_cube:
            out.append(f"Cube '{cname}' changed its default type from {oc.default_type} to {nc.default_type}.")
    return out


STRUCTURE_SUGGESTION = ("Keep every existing element, its children and weights, attribute, hierarchy and cube as they are, and add new ones "
                        "beside them. Moves, deletes, renames and type changes come with 8b; until then compile with --discard-commits "
                        "to start over without the commits.")


def check_additive(old, new) -> None:
    """Refuse a change that is not additive, naming each change (StructureError)."""
    changes = structure_changes(old, new)
    if changes:
        n = len(changes)
        raise StructureError(f"The new model changes {n} thing{'s' if n != 1 else ''} the committed data depends on, and only additions keep commits.",
                             changes, STRUCTURE_SUGGESTION)
