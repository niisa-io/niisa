# SPDX-License-Identifier: AGPL-3.0-only
"""Structure operations on the model document (stage plan 8a.3).

A sandbox's structure is the committed document with its operations applied, compiled with the
base's ledger so every id stays where it was. 8a.1's subset operations also live in the subset
pools the API keeps; the operations here (rules and labels) change the compiled model, so a
sandbox holding one gets its own model and engine (the rebuild path).

Operations, as the API records them (and the commit log keeps):
    {"op": "save_subset" | "delete_subset", "dimension", "subset", "definition"?}
    {"op": "save_rule", "cube", "rule": name, "definition": rule as written, "before": name | None}
    {"op": "delete_rule", "cube", "rule": name}
    {"op": "set_metadata", "target": {...}, "set": {field: value}}
    {"op": "add_dimension", "dimension": name, "definition": a format 1 dimension}
    {"op": "add_elements", "dimension", "under": total | None, "hierarchy": new hierarchy | None,
     "elements": outline lines, "metadata": {name: element metadata} | None, "after": sibling | None}
    {"op": "add_attribute", "dimension", "attribute": name, "definition": {"kind", "type"?}}
    {"op": "add_cube", "cube": name, "definition": a format 1 cube}
    {"op": "rename", "kind": "element" | "dimension" | "cube" | "attribute", "dimension"?, "from", "to"}
      (8b.1: everything that names it is rewritten, rule texts included; renames.py)
    {"op": "relink", "link", "kind", "dimension"?, "from", "to"}
      (8b.1: a link follows a rename committed in the model it reads; the server adds it)
    {"op": "move_element", "dimension", "element", "from": parent | None, "to": parent | None,
     "weight": weight | None, "before": sibling | None}
      (8b: take the element (with what is under it) from one parent and put it under another,
      reweight it in place (from = to), share it under a second parent (no from), or take it
      out of a parent (no to); its id and its cells stay, totals change. "was" is its weight
      and next sibling under from, so the undo moves it back to where it was)
    {"op": "delete_element", "dimension", "element"}
      (8b: out of every parent and the element list, into the dimension's "deleted_elements": it keeps
      its id and nothing reaches it; its children stay, standalone if nowhere else. "was" is
      its parents (weight, next sibling), children and metadata: the undo is restore_element)
    {"op": "restore_element", "dimension", "element", "parents", "children", "metadata"}
      (8b: the undo of a delete, from its "was"; the cells come back with the revert's writes)
    {"op": "save_link", "link": name, "definition": a link as the document writes it}
      (8b: adds the link, or replaces the one of that name; "was" is the one it replaced)
    {"op": "delete_link", "link": name}
      (8b: the link gets "deleted": true: its cube keeps its id, hidden, and is filled no more;
      "was" is its definition, so the undo is save_link with it)
    {"op": "save_grant" | "delete_grant", "dimension", "role", "element" | "subset", "right"?}
      (security step 1a: a role's right on an element or subset, in the dimension's "grants";
      "was" is the grant it replaced or removed. A deleted element's grants go into the delete's
      "was" and come back with restore_element)
    {"op": "save_rights" | "delete_rights", "role", "cube", "slice"?, "rule"?, "deciders"?}
      (security step 4a: a role's rights rule on a cube, or on a slice of it, in the document's
      "rights"; "was" is the rule it replaced or removed)
    {"op": "delete_attribute" | "restore_attribute", "dimension", "attribute"}
      (8b: the declaration gets "deleted": true, or loses it: it stays declared, so every
      attribute keeps its id; its values are cleared in the sandbox like a deleted element's)
    {"op": "delete_dimension" | "restore_dimension", "dimension"}
      (8b: the same for a dimension no live cube uses; its attribute cube and values go with it)
    {"op": "delete_cube" | "restore_cube", "cube"}
      (8b: the cube's document entry gets "deleted": true, or loses it: it keeps its id, rules
      and cells, and no name reaches it, so a revert brings it back as it was)
Each also gets "was": what it replaced, so revert can put it back. Additions (8a.4) replace
nothing: revert keeps what they added and empties its cells."""

from __future__ import annotations

import copy
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .grants import grant_on, grant_target, same_target
from .model import normalise

RULE_NAME = re.compile(r"^\s*rule\s+([A-Za-z_]\w*)")
SUBSET_OPS = ("save_subset", "delete_subset")
RULE_OPS = ("save_rule", "delete_rule")
GRANT_OPS = ("save_grant", "delete_grant")
RIGHTS_OPS = ("save_rights", "delete_rights")


def slice_key(sl: object) -> tuple:
    """A rights rule's slice as names compare (security step 4a)."""
    return tuple(sorted((normalise(str(k)), normalise(str(v))) for k, v in sl.items())) if isinstance(sl, dict) else ()


def rights_key(r: object) -> tuple:
    """Which cells of which cube a rights rule covers, for which role: one rule each."""
    if not isinstance(r, dict):
        return ()
    return (normalise(str(r.get("role"))), normalise(str(r.get("cube"))), slice_key(r.get("slice")))


def rights_entry(op: dict) -> dict:
    """A rights rule as the document holds it, from a save_rights."""
    return {"role": op["role"], "cube": op["cube"], **({"slice": copy.deepcopy(op["slice"])} if op.get("slice") else {}),
            "rule": op["rule"], **({"deciders": list(op["deciders"])} if op.get("deciders") else {})}
ADD_OPS = ("add_dimension", "add_elements", "add_attribute", "add_cube")

# What set_metadata can change, per target.
METADATA_FIELDS = {"model": ("description", "settings"), "dimension": ("description", "default", "display_alias", "closed_through"), "attribute": ("description",),
                   "cube": ("description", "default_type", "default_format", "type_dimensions"), "element": ("description", "unit", "aliases", "type", "format")}
TYPE_FIELDS = ("type", "default_type", "type_dimensions")  # 8b.2: set_metadata fields that change cell types (type_dimensions Dec 5)


def retypes(op: dict) -> bool:
    """Does a set_metadata operation change an element's type, or a cube's default type or type
    dimensions (8b.2; type_dimensions Dec 5)?"""
    return op.get("op") == "set_metadata" and any(k in TYPE_FIELDS for k in op.get("set") or {})


def retyped(ops) -> Tuple[set, set]:
    """(dimension, element) pairs and cubes, normalised, whose types set_metadata operations change."""
    elements, cubes = set(), set()
    for op in ops or []:
        if retypes(op):
            t = op["target"]
            if "element" in t:
                elements.add((normalise(t["dimension"]), normalise(t["element"])))
            elif "cube" in t:
                cubes.add(normalise(t["cube"]))
    return elements, cubes


def rule_text(entry: object) -> str:
    return entry.get("rule", "") if isinstance(entry, dict) else str(entry)  # type: ignore[return-value]


def rule_name(entry: object) -> Optional[str]:
    m = RULE_NAME.match(rule_text(entry))
    return m.group(1) if m else None


def target_kind(target: dict) -> str:
    if "attribute" in target:
        return "attribute"
    if "element" in target:
        return "element"
    if "dimension" in target:
        return "dimension"
    return "cube" if "cube" in target else "model"


def outline_name(line: str) -> str:
    """The element a line of an outline names, without its indent and weight prefix."""
    text = line.strip()
    if text[:1] in ("-", "~", "+"):
        return text[1:].strip()
    if text[:1] == "*":
        return text[1:].partition(" ")[2].strip()
    return text


def outline_depth(line: str) -> int:
    return (len(line) - len(line.lstrip(" "))) // 2


def added_names(op: dict) -> List[str]:
    """The names an add_elements operation lists, in order."""
    return [outline_name(line) for line in op["elements"] if line.strip()]


def op_key(op: dict) -> Tuple[str, ...]:
    """What an operation is about: two operations with the same key change the same thing.
    Additions change nothing that exists, so each has a key of its own."""
    if op["op"] in ADD_OPS:
        name = op.get("cube") if op["op"] == "add_cube" else op["dimension"]
        rest = op.get("attribute") if op["op"] == "add_attribute" else \
            ",".join(normalise(n) for n in added_names(op)) if op["op"] == "add_elements" else ""
        return ("add", op["op"], normalise(str(name)), str(rest))
    if op["op"] in SUBSET_OPS:
        return ("subset", op["dimension"], normalise(op["subset"]))
    if op["op"] in RULE_OPS:
        return ("rule", op["cube"], normalise(op["rule"]))
    if op["op"] in GRANT_OPS:
        return ("grant", normalise(op["dimension"]), normalise(op["role"]), *grant_target(op))
    if op["op"] in RIGHTS_OPS:
        return ("rights", *rights_key(op))
    if op["op"] == "move_element":
        return ("move", normalise(op["dimension"]), normalise(op["element"]))
    if op["op"] in ("save_link", "delete_link"):
        return ("link", normalise(op["link"]))
    if op["op"] in ("delete_cube", "restore_cube"):
        return ("cube", normalise(op["cube"]))
    if op["op"] in ("delete_dimension", "restore_dimension"):
        return ("dimension", normalise(op["dimension"]))
    if op["op"] in ("delete_attribute", "restore_attribute"):
        return ("attribute", normalise(op["dimension"]), normalise(op["attribute"]))
    if op["op"] in ("delete_element", "restore_element"):
        return ("element", normalise(op["dimension"]), normalise(op["element"]))
    if op["op"] in ("add_cube_dimension", "remove_cube_dimension"):
        return ("cube_dimension", normalise(op["cube"]), normalise(op["dimension"]))
    if op["op"] in ("rename", "relink"):  # each its own: renames apply in order
        return (op["op"], normalise(str(op.get("link") or "")), op["kind"], normalise(str(op.get("dimension") or "")), normalise(op["from"]), normalise(op["to"]))
    t = op["target"]
    return ("metadata", target_kind(t), *(normalise(str(t[k])) for k in ("dimension", "element", "attribute", "cube") if k in t))


def op_label(op: dict) -> dict:
    """The thing an operation changes, as diff_sandbox, refresh and revert name it."""
    kind = op["op"]
    if kind == "add_dimension":
        return {"dimension": op["dimension"]}
    if kind == "add_elements":
        return {"dimension": op["dimension"], "elements": added_names(op)}
    if kind == "add_attribute":
        return {"dimension": op["dimension"], "attribute": op["attribute"]}
    if kind == "add_cube":
        return {"cube": op["cube"]}
    if op["op"] in SUBSET_OPS:
        return {"dimension": op["dimension"], "subset": op["subset"]}
    if op["op"] in RULE_OPS:
        return {"cube": op["cube"], "rule": op["rule"]}
    if op["op"] in GRANT_OPS:
        return {"dimension": op["dimension"], "grant": op["role"], **grant_on(op), **({"right": op["right"]} if op["op"] == "save_grant" else {"deleted": True})}
    if op["op"] in RIGHTS_OPS:
        return {"cube": op["cube"], "rights": op["role"], **({"slice": op["slice"]} if op.get("slice") else {}),
                **({"rule": op["rule"]} if op["op"] == "save_rights" else {"deleted": True})}
    if op["op"] in ("delete_element", "restore_element"):
        return {op["op"].split("_")[0]: op["element"], "dimension": op["dimension"]}
    if op["op"] in ("save_link", "delete_link"):
        return {"link": op["link"], **({"deleted": True} if op["op"] == "delete_link" else {})}
    if op["op"] in ("delete_cube", "restore_cube"):
        return {op["op"].split("_")[0]: op["cube"], "what": "cube"}
    if op["op"] in ("delete_dimension", "restore_dimension"):
        return {op["op"].split("_")[0]: op["dimension"], "what": "dimension"}
    if op["op"] in ("delete_attribute", "restore_attribute"):
        return {op["op"].split("_")[0]: op["attribute"], "what": "attribute", "dimension": op["dimension"]}
    if op["op"] == "move_element":
        return {"move": op["element"], "dimension": op["dimension"], "from": op.get("from"), "to": op.get("to"),
                **({"weight": op["weight"]} if op.get("weight") is not None else {})}
    if kind == "add_cube_dimension":
        return {"cube": op["cube"], "add": op["dimension"], "at": op["at"]}
    if kind == "remove_cube_dimension":
        return {"cube": op["cube"], "remove": op["dimension"], "keep": op["keep"]}
    if op["op"] == "rename":
        return {"rename": op["kind"], **({"dimension": op["dimension"]} if op.get("dimension") else {}), "from": op["from"], "to": op["to"]}
    if op["op"] == "relink":
        return {"link": op["link"], "follows": op["kind"], **({"dimension": op["dimension"]} if op.get("dimension") else {}), "from": op["from"], "to": op["to"]}
    return {"metadata": target_kind(op["target"]), **op["target"]}


def changes_model(op: dict) -> bool:
    return op["op"] not in SUBSET_OPS


# ----- applying operations to a document -------------------------------------------------------

def _find(items: list, name: str, what: str) -> dict:
    for item in items:
        if normalise(str(item.get("name", ""))) == normalise(name):
            return item
    raise ValueError(f"the document has no {what} '{name}'")


def _rules(cube: dict) -> list:
    rules = cube.get("rules")
    if not isinstance(rules, list):
        rules = cube["rules"] = []
    return rules


def _rule_at(rules: list, name: str) -> Optional[int]:
    return next((i for i, r in enumerate(rules) if normalise(rule_name(r) or "") == normalise(name)), None)


def _was_rule(rules: list, i: Optional[int]) -> Optional[dict]:
    if i is None:
        return None
    return {"definition": copy.deepcopy(rules[i]), "before": rule_name(rules[i + 1]) if i + 1 < len(rules) else None}


def _element_meta(dim: dict, name: str) -> dict:
    elements = dim.get("elements")
    if isinstance(elements, list):
        elements = dim["elements"] = {e: {} for e in elements}
    elif not isinstance(elements, dict):
        elements = dim["elements"] = {}
    key = next((k for k in elements if normalise(k) == normalise(name)), None)
    if key is None:
        key = name
        elements[key] = {}
    if elements[key] is None:
        elements[key] = {}
    return elements[key]


def _metadata_holder(doc: dict, target: dict) -> dict:
    kind = target_kind(target)
    if kind == "model":
        return doc
    if kind == "cube":
        return _find(doc["cubes"], target["cube"], "cube")
    dim = _find(doc["dimensions"], target["dimension"], "dimension")
    if kind == "attribute":
        attrs = dim.get("attributes") or {}
        name = next(n for n in attrs if normalise(n) == normalise(target["attribute"]))
        if not isinstance(attrs[name], dict):
            attrs[name] = {}
        return attrs[name]
    return dim if kind == "dimension" else _element_meta(dim, target["element"])


def _weight_of(line: str) -> object:
    """A line's weight prefix as a consolidation takes it: -1, 0, 1, or the weight's text."""
    text = line.strip()
    if text[:1] in ("-", "~", "+"):
        return {"-": -1, "~": 0, "+": 1}[text[0]]
    if text[:1] == "*":
        return text[1:].partition(" ")[0]
    return 1


def _consolidations_of(lines: List[str]) -> Tuple[list, Dict[str, list]]:
    """Outline lines relative to a parent, as consolidation pairs: the parent's new children,
    and the children of each new total among them."""
    top: list = []
    nested: Dict[str, list] = {}
    stack: List[Tuple[int, str]] = []
    for line in lines:
        if not line.strip():
            continue
        depth, name = outline_depth(line), outline_name(line)
        while stack and stack[-1][0] >= depth:
            stack.pop()
        (nested.setdefault(stack[-1][1], []) if stack else top).append([name, _weight_of(line)])
        stack.append((depth, name))
    return top, nested


def _insert_under(dim: dict, under: str, lines: List[str], after: Optional[str]) -> None:
    """Put outline lines (relative: indent 0 is a child) under a total, wherever the document
    lists its children: in each outline that lists them, or in its consolidations. A total with
    no children listed (a leaf) gets them in consolidations; the additive check then refuses it."""
    lines = [line for line in lines if line.strip()]
    done = False
    for outline in (dim.get("hierarchies") or {}).values():
        i = 0
        while i < len(outline):
            line = outline[i]
            if not line.strip() or normalise(outline_name(line)) != normalise(under):
                i += 1
                continue
            d = outline_depth(line)
            end = i + 1
            while end < len(outline) and (not outline[end].strip() or outline_depth(outline[end]) > d):
                end += 1
            if end == i + 1:  # listed here without children
                i += 1
                continue
            at = end
            if after is not None:
                for j in range(i + 1, end):
                    if outline[j].strip() and outline_depth(outline[j]) == d + 1 and normalise(outline_name(outline[j])) == normalise(after):
                        at = j + 1
                        while at < end and (not outline[at].strip() or outline_depth(outline[at]) > d + 1):
                            at += 1
                        break
            outline[at:at] = [" " * (2 * (d + 1)) + line for line in lines]
            done = True
            i = end + len(lines)
    if done:
        return
    _into_consolidations(dim, under, lines, after)


def _into_consolidations(dim: dict, under: str, lines: List[str], after: Optional[str]) -> None:
    """_insert_under for a total no outline lists children of: its children go in consolidations."""
    top, nested = _consolidations_of(lines)
    cons = dim.get("consolidations")
    if not isinstance(cons, dict):
        cons = dim["consolidations"] = {}
    key = next((k for k in cons if normalise(k) == normalise(under)), under)
    children = cons.get(key)
    if isinstance(children, dict):
        items = list(children.items())
        at = next((i + 1 for i, (c, _) in enumerate(items) if after is not None and normalise(c) == normalise(after)), len(items))
        items[at:at] = [(n, w) for n, w in top]
        cons[key] = dict(items)
    else:
        children = list(children or [])
        at = next((i + 1 for i, c in enumerate(children) if after is not None
                   and normalise(c if isinstance(c, str) else str(c[0])) == normalise(after)), len(children))
        children[at:at] = top
        cons[key] = children
    for parent, kids in nested.items():
        cons[parent] = kids


def _add_to_document(doc: dict, op: dict) -> None:
    kind = op["op"]
    if kind == "add_dimension":
        doc.setdefault("dimensions", []).append(copy.deepcopy(op["definition"]))
        return
    if kind == "add_cube":
        doc.setdefault("cubes", []).append(copy.deepcopy(op["definition"]))
        return
    dim = _find(doc["dimensions"], op["dimension"], "dimension")
    if kind == "add_attribute":
        attrs = dim.get("attributes")
        if not isinstance(attrs, dict):
            attrs = dim["attributes"] = {}
        attrs[op["attribute"]] = copy.deepcopy(op["definition"])
        return
    lines = list(op["elements"])
    if op.get("hierarchy") is not None:
        hierarchies = dim.get("hierarchies")
        if not isinstance(hierarchies, dict):
            hierarchies = dim["hierarchies"] = {}
        hierarchies[op["hierarchy"]] = lines
    elif op.get("under") is not None:
        _insert_under(dim, op["under"], lines, op.get("after"))
    else:  # standalone leaves
        elements = dim.get("elements")
        if isinstance(elements, list):
            elements.extend(outline_name(line) for line in lines if line.strip())
        else:
            for line in lines:
                if line.strip():
                    _element_meta(dim, outline_name(line))
    for name, meta in (op.get("metadata") or {}).items():
        _element_meta(dim, name).update(copy.deepcopy(meta))


def apply_to_document(doc: dict, op: dict) -> Optional[dict]:
    """Apply one operation to a model document (in place); returns what it replaced."""
    kind = op["op"]
    if kind in ADD_OPS:
        _add_to_document(doc, op)
        return None
    if kind == "rename":
        _rename(doc, op)
        return None
    if kind == "add_cube_dimension":
        return _add_cube_dimension(doc, op)
    if kind == "remove_cube_dimension":
        return _remove_cube_dimension(doc, op)
    if kind == "move_element":
        return _move(doc, op)
    if kind in ("save_link", "delete_link"):
        links = doc.get("links")
        if not isinstance(links, list):
            links = doc["links"] = []
        at = next((i for i, l in enumerate(links) if isinstance(l, dict) and normalise(str(l.get("name"))) == normalise(op["link"])), None)
        was = None if at is None or links[at].get("deleted") is True else copy.deepcopy(links[at])
        if kind == "delete_link":
            if at is not None:
                links[at]["deleted"] = True
            return was
        new = copy.deepcopy(op["definition"])
        new.pop("deleted", None)
        if at is None:
            links.append(new)
        else:
            links[at] = new  # replaced where it was (a deleted one comes back in its place)
        return was
    if kind in ("delete_attribute", "restore_attribute"):
        dim = _find(doc["dimensions"], op["dimension"], "dimension")
        attrs = dim.get("attributes") or {}
        key = next(k for k in attrs if normalise(k) == normalise(op["attribute"]))
        if kind == "delete_attribute":
            attrs[key]["deleted"] = True
        else:
            attrs[key].pop("deleted", None)
        return None
    if kind in ("delete_dimension", "restore_dimension"):
        dim = _find(doc["dimensions"], op["dimension"], "dimension")
        if kind == "delete_dimension":
            dim["deleted"] = True
        else:
            dim.pop("deleted", None)
        return None
    if kind in ("delete_cube", "restore_cube"):
        cube = _find(doc["cubes"], op["cube"], "cube")
        if kind == "delete_cube":
            cube["deleted"] = True
        else:
            cube.pop("deleted", None)
        return None
    if kind == "delete_element":
        return _delete(doc, op)
    if kind == "restore_element":
        _restore(doc, op)
        return None
    if kind == "relink":
        from .renames import relink_document
        relink_document(doc, op)
        return None
    if kind in RIGHTS_OPS:
        rights = doc.get("rights")
        if not isinstance(rights, list):
            rights = doc["rights"] = []
        at = next((i for i, r in enumerate(rights) if rights_key(r) == rights_key(op)), None)
        was = copy.deepcopy(rights[at]) if at is not None else None
        if kind == "delete_rights":
            if at is not None:
                del rights[at]
        elif at is None:
            rights.append(rights_entry(op))
        else:
            rights[at] = rights_entry(op)  # replaced where it was
        if not rights:
            del doc["rights"]
        return was
    if kind in GRANT_OPS:
        dim = _find(doc["dimensions"], op["dimension"], "dimension")
        grants = dim.get("grants")
        if not isinstance(grants, list):
            grants = dim["grants"] = []
        at = next((i for i, g in enumerate(grants) if isinstance(g, dict) and normalise(str(g.get("role"))) == normalise(op["role"])
                   and same_target(g, op)), None)
        was = copy.deepcopy(grants[at]) if at is not None else None
        if kind == "delete_grant":
            if at is not None:
                del grants[at]
        else:
            new = {"role": op["role"], **grant_on(op), "right": op["right"]}
            if at is None:
                grants.append(new)
            else:
                grants[at] = new  # replaced where it was
        if not grants:
            del dim["grants"]
        return was
    if kind in SUBSET_OPS:
        dim = _find(doc["dimensions"], op["dimension"], "dimension")
        subsets = dim.get("subsets")
        if not isinstance(subsets, dict):
            subsets = dim["subsets"] = {}
        key = next((k for k in subsets if normalise(k) == normalise(op["subset"])), None)
        was = subsets.get(key) if key is not None else None
        if kind == "delete_subset":
            if key is not None:
                del subsets[key]
        elif key is None:
            subsets[op["subset"]] = copy.deepcopy(op["definition"])
        else:  # replaced where it was
            dim["subsets"] = {(op["subset"] if k == key else k): (copy.deepcopy(op["definition"]) if k == key else v) for k, v in subsets.items()}
        if not dim["subsets"]:
            del dim["subsets"]
        return copy.deepcopy(was)
    if kind in RULE_OPS:
        rules = _rules(_find(doc["cubes"], op["cube"], "cube"))
        i = _rule_at(rules, op["rule"])
        was = _was_rule(rules, i)
        if i is not None:
            del rules[i]
        if kind == "save_rule":
            at = i if i is not None else len(rules)
            if op.get("before") is not None:
                j = _rule_at(rules, op["before"])
                at = j if j is not None else len(rules)
            rules.insert(at, copy.deepcopy(op["definition"]))
        return was
    holder = _metadata_holder(doc, op["target"])
    was = {}
    for field, value in op["set"].items():
        was[field] = copy.deepcopy(holder.get(field))
        if value is None:
            holder.pop(field, None)
        else:
            holder[field] = copy.deepcopy(value)
    return was


def _subtree_end(outline: List[str], i: int) -> int:
    """The line after the outline line i and the lines under it."""
    d, end = outline_depth(outline[i]), i + 1
    while end < len(outline) and (not outline[end].strip() or outline_depth(outline[end]) > d):
        end += 1
    return end


def _child_line(outline: List[str], i: int, end: int, name: str) -> Optional[int]:
    """The line of child `name` among the children outline line i lists (lines i+1 to end)."""
    d = outline_depth(outline[i])
    return next((j for j in range(i + 1, end) if outline[j].strip() and outline_depth(outline[j]) == d + 1
                 and normalise(outline_name(outline[j])) == normalise(name)), None)


def _same(a: object, b: str) -> bool:
    return normalise(a if isinstance(a, str) else str(a[0])) == normalise(b)  # type: ignore[index]


def _detach(dim: dict, parent: str, el: str) -> Tuple[bool, object, Optional[str], Optional[List[str]]]:
    """Take `el` from every listing of `parent`'s children: whether it was there, its weight and
    the sibling after it (from the first listing), and its outline lines (relative) if an
    outline listed it, with what is under it."""
    found, weight, before, block = False, None, None, None
    for outline in (dim.get("hierarchies") or {}).values():
        i = 0
        while i < len(outline):
            if not outline[i].strip() or normalise(outline_name(outline[i])) != normalise(parent):
                i += 1
                continue
            end = _subtree_end(outline, i)
            j = _child_line(outline, i, end, el)
            if j is None:
                i = max(end, i + 1)
                continue
            k = _subtree_end(outline, j)
            if not found:
                found, weight = True, _weight_of(outline[j])
                n = k
                while n < end and not outline[n].strip():
                    n += 1
                before = outline_name(outline[n]) if n < end else None
                cut = 2 * outline_depth(outline[j])
                block = [line[cut:] for line in outline[j:k] if line.strip()]
            del outline[j:k]
            i = end - (k - j)
    cons = dim.get("consolidations")
    key = next((k for k in cons if normalise(k) == normalise(parent)), None) if isinstance(cons, dict) else None
    if key is not None:
        children = cons[key]  # type: ignore[index]
        items = list(children.items()) if isinstance(children, dict) else list(children or [])
        at = next((i for i, c in enumerate(items) if _same(c, el)), None)
        if at is not None:
            if not found:
                c = items[at]
                found, weight = True, (1 if isinstance(c, str) else c[1])
                nxt = items[at + 1] if at + 1 < len(items) else None
                before = None if nxt is None else (nxt if isinstance(nxt, str) else str(nxt[0]))
            del items[at]
            cons[key] = dict(items) if isinstance(children, dict) else items  # type: ignore[index]
    return found, weight, before, block


def _attach(dim: dict, parent: str, el: str, weight: object, before: Optional[str], block: Optional[List[str]]) -> None:
    """Put `el` under `parent` (before sibling `before`, else last) in every listing of
    `parent`'s children, with the lines under it that `block` brings."""
    lines = [_weight_prefix(weight) + (outline_name(block[0]) if block else el)] + list((block or [])[1:])
    in_outline = listed = False
    for outline in (dim.get("hierarchies") or {}).values():
        i = 0
        while i < len(outline):
            if not outline[i].strip() or normalise(outline_name(outline[i])) != normalise(parent):
                i += 1
                continue
            end = _subtree_end(outline, i)
            if end == i + 1:
                i += 1
                continue
            at = _child_line(outline, i, end, before) if before is not None else None
            d = outline_depth(outline[i])
            outline[at if at is not None else end:at if at is not None else end] = ["  " * (d + 1) + line for line in lines]
            in_outline = listed = True
            i = end + len(lines)
    cons = dim.get("consolidations")
    key = next((k for k in cons if normalise(k) == normalise(parent)), None) if isinstance(cons, dict) else None
    if key is not None:
        children = cons[key]  # type: ignore[index]
        items = list(children.items()) if isinstance(children, dict) else list(children or [])
        at = next((i for i, c in enumerate(items) if before is not None and _same(c, before)), len(items))
        name = outline_name(lines[0])
        items.insert(at, (name, weight) if isinstance(children, dict) else (name if weight == 1 else [name, weight]))
        cons[key] = dict(items) if isinstance(children, dict) else items  # type: ignore[index]
        listed = True
    if not listed:  # 8b: a total that became a leaf (its last child deleted) gets it back
        if not isinstance(cons, dict):
            cons = dim["consolidations"] = {}
        cons[parent] = [outline_name(lines[0]) if weight == 1 else [outline_name(lines[0]), weight]]
        in_outline = False
    if not in_outline:
        _keep_children(dim, block)


def _keep_children(dim: dict, block: Optional[List[str]]) -> None:
    """Keep what outline lines `block` put under its elements, as consolidations, where the
    document lists those children nowhere else."""
    if not block or len(block) < 2:
        return
    _, nested = _consolidations_of(block)
    cons = dim.get("consolidations")
    if not isinstance(cons, dict):
        cons = dim["consolidations"] = {}
    for parent, kids in nested.items():
        if not any(normalise(k) == normalise(parent) for k in cons):
            cons[parent] = kids


def _reweight(dim: dict, parent: str, el: str, weight: object, before: Optional[str], last: bool = False) -> Optional[dict]:
    """move_element with from = to: the element's weight (None keeps it) and, with `before` (or
    `last`, which only an undo sets), its place, changed where each listing of `parent`'s
    children has it."""
    was = None
    for outline in (dim.get("hierarchies") or {}).values():
        i = 0
        while i < len(outline):
            if not outline[i].strip() or normalise(outline_name(outline[i])) != normalise(parent):
                i += 1
                continue
            end = _subtree_end(outline, i)
            j = _child_line(outline, i, end, el)
            if j is None:
                i = max(end, i + 1)
                continue
            k = _subtree_end(outline, j)
            n = k
            while n < end and not outline[n].strip():
                n += 1
            if was is None:
                was = {"weight": _weight_of(outline[j]), "before": outline_name(outline[n]) if n < end else None}
            d = outline_depth(outline[j])
            w = weight if weight is not None else _weight_of(outline[j])
            block = ["  " * d + _weight_prefix(w) + outline_name(outline[j])] + outline[j + 1:k]
            del outline[j:k]
            end -= k - j
            at = _child_line(outline, i, end, before) if before is not None else None
            at = end if last else j if at is None else at
            outline[at:at] = block
            i = end + len(block)
    cons = dim.get("consolidations")
    key = next((k for k in cons if normalise(k) == normalise(parent)), None) if isinstance(cons, dict) else None
    if key is not None:
        children = cons[key]  # type: ignore[index]
        items = list(children.items()) if isinstance(children, dict) else list(children or [])
        at = next((i for i, c in enumerate(items) if _same(c, el)), None)
        if at is not None:
            c = items.pop(at)
            name, old = (c, 1) if isinstance(c, str) else (c[0], c[1])
            if was is None:
                nxt = items[at] if at < len(items) else None
                was = {"weight": old, "before": None if nxt is None else (nxt if isinstance(nxt, str) else str(nxt[0]))}
            w = weight if weight is not None else old
            to = len(items) if last else next((i for i, x in enumerate(items) if before is not None and _same(x, before)), at)
            items.insert(to, (name, w) if isinstance(children, dict) else (name if w == 1 else [name, w]))
            cons[key] = dict(items) if isinstance(children, dict) else items  # type: ignore[index]
    if was is None:
        raise ValueError(f"'{el}' is not under '{parent}' in '{dim.get('name')}'")
    return was


def _move(doc: dict, op: dict) -> Optional[dict]:
    """8b: move_element on the document. Returns the weight and next sibling it had under from."""
    dim = _find(doc["dimensions"], op["dimension"], "dimension")
    el, frm, to = op["element"], op.get("from"), op.get("to")
    was, block = None, None
    if frm is not None and to is not None and normalise(frm) == normalise(to):
        return _reweight(dim, frm, el, op.get("weight"), op.get("before"), bool(op.get("last")))
    if frm is not None:
        found, weight, before, block = _detach(dim, frm, el)
        if not found:
            raise ValueError(f"'{el}' is not under '{frm}' in '{dim['name']}'")
        was = {"weight": weight, "before": before}
    if to is not None:
        weight = op["weight"] if op.get("weight") is not None else (was["weight"] if was else 1)
        _attach(dim, to, el, weight, op.get("before"), block)
    else:
        _keep_children(dim, block)
        elements = dim.get("elements")
        if isinstance(elements, list):
            if not any(isinstance(e, str) and normalise(e) == normalise(el) for e in elements):
                elements.append(el)
        else:
            _element_meta(dim, el)
    return was


def _parents_in(dim: dict, el: str) -> List[str]:
    """The parents the document lists `el` under, in the order it lists them."""
    out: List[str] = []

    def add(name: str) -> None:
        if not any(normalise(n) == normalise(name) for n in out):
            out.append(name)

    for outline in (dim.get("hierarchies") or {}).values():
        stack: List[Tuple[int, str]] = []
        for line in outline:
            if not line.strip():
                continue
            d, name = outline_depth(line), outline_name(line)
            while stack and stack[-1][0] >= d:
                stack.pop()
            if stack and normalise(name) == normalise(el):
                add(stack[-1][1])
            stack.append((d, name))
    cons = dim.get("consolidations")
    for parent, children in (cons.items() if isinstance(cons, dict) else []):
        items = list(children) if isinstance(children, dict) else list(children or [])
        if any(_same(c, el) for c in items):
            add(parent)
    return out


def _ensure_listed(dim: dict, name: str) -> None:
    elements = dim.get("elements")
    if isinstance(elements, list):
        if not any(isinstance(e, str) and normalise(e) == normalise(name) for e in elements):
            elements.append(name)
    else:
        _element_meta(dim, name)


def _delete(doc: dict, op: dict) -> dict:
    """8b: delete_element on the document. Returns its parents, children and metadata."""
    dim = _find(doc["dimensions"], op["dimension"], "dimension")
    el = op["element"]
    parents, block, tops = [], None, []
    hierarchies = dim.get("hierarchies") if isinstance(dim.get("hierarchies"), dict) else {}
    for i, (h, outline) in enumerate(list(hierarchies.items())):  # a hierarchy it tops goes with it
        lines = [line for line in outline if line.strip()]
        if lines and outline_depth(lines[0]) == 0 and normalise(outline_name(lines[0])) == normalise(el):
            tops.append([h, i])
            block = block or lines
            del hierarchies[h]
    if "hierarchies" in dim and not dim["hierarchies"]:
        del dim["hierarchies"]
    for p in _parents_in(dim, el):
        _, weight, before, b = _detach(dim, p, el)
        parents.append([p, weight, before])
        block = block or b
    children = None
    if block and len(block) > 1:
        _, nested = _consolidations_of(block)
        children = nested.get(outline_name(block[0]))
        name = outline_name(block[0])
        cons = dim.get("consolidations")
        if not isinstance(cons, dict):
            cons = dim["consolidations"] = {}
        for parent, kids in nested.items():
            if normalise(parent) != normalise(name) and not any(normalise(k) == normalise(parent) for k in cons):
                cons[parent] = kids
    cons = dim.get("consolidations")
    key = next((k for k in cons if normalise(k) == normalise(el)), None) if isinstance(cons, dict) else None
    if key is not None:
        listed = cons.pop(key)  # type: ignore[union-attr]
        if children is None:
            items = list(listed.items()) if isinstance(listed, dict) else list(listed or [])
            children = [[c, 1] if isinstance(c, str) else list(c) for c in items]
        if not cons:
            del dim["consolidations"]
    for c in children or []:
        _ensure_listed(dim, str(c[0]))  # its children stay, standalone if nowhere else
    metadata = None
    elements = dim.get("elements")
    if isinstance(elements, dict):
        key = next((k for k in elements if normalise(k) == normalise(el)), None)
        if key is not None:
            metadata = elements.pop(key) or {}
    elif isinstance(elements, list):
        dim["elements"] = [e for e in elements if not (isinstance(e, str) and normalise(e) == normalise(el))]
    dim.setdefault("deleted_elements", []).append(el)
    # security step 1a: its grants go with it (a later element of its name must not take them)
    grants = [g for g in dim.get("grants") or [] if isinstance(g, dict) and "element" in g and normalise(str(g["element"])) == normalise(el)]
    if grants:
        dim["grants"] = [g for g in dim["grants"] if not any(g is x for x in grants)]
        if not dim["grants"]:
            del dim["grants"]
    return {"parents": parents, "children": children, "metadata": metadata, **({"hierarchies": tops} if tops else {}),
            **({"grants": copy.deepcopy(grants)} if grants else {})}


def _restore(doc: dict, op: dict) -> None:
    """8b: restore_element, the undo of a delete: back in its parents, with its children and metadata."""
    dim = _find(doc["dimensions"], op["dimension"], "dimension")
    el = op["element"]
    dim["deleted_elements"] = [n for n in dim.get("deleted_elements") or [] if normalise(n) != normalise(el)]
    if not dim["deleted_elements"]:
        del dim["deleted_elements"]
    if op.get("metadata") is not None:
        _element_meta(dim, el).update(copy.deepcopy(op["metadata"]))
    elif not op.get("parents") and not op.get("children"):
        _ensure_listed(dim, el)
    if op.get("children"):
        cons = dim.get("consolidations")
        if not isinstance(cons, dict):
            cons = dim["consolidations"] = {}
        cons[el] = [c[0] if c[1] == 1 else list(c) for c in op["children"]]
    for h, at in op.get("hierarchies") or []:  # back at its place: the first hierarchy is the dimension's default
        items = list((dim.get("hierarchies") or {}).items())
        items.insert(min(at, len(items)), (h, [el]))
        dim["hierarchies"] = dict(items)
    for p, weight, before in op.get("parents") or []:
        _attach(dim, p, el, weight, before, None)
    for g in op.get("grants") or []:  # its grants back, unless one was given since for the same role
        have = dim.setdefault("grants", [])
        if not any(isinstance(x, dict) and "element" in x and normalise(str(x.get("role"))) == normalise(str(g["role"]))
                   and normalise(str(x["element"])) == normalise(el) for x in have):
            have.append(copy.deepcopy(g))


def _rename(doc: dict, op: dict) -> None:
    """8b.1: rule texts are rewritten against the model before the rename, then the document."""
    from .model import Model
    from .renames import rename_document, rename_rule
    model = Model.from_dict(copy.deepcopy(doc))
    fmt = 1 if doc.get("format") == 1 else 0
    texts = []
    for c in doc.get("cubes") or []:
        rules = c.get("rules") or []
        texts.append([rename_rule(rule_text(r), c["name"], model, op, fmt) for r in rules])
    # security step 4a: a rights rule's text is an expression; renamed as a rule of its cube
    rights = [rename_rights(r, model, op) for r in doc.get("rights") or []] if isinstance(doc.get("rights"), list) else []
    rename_document(doc, op)
    for r, new in zip(doc.get("rights") or [], rights):
        if isinstance(r, dict) and new is not None:
            r["rule"] = new
    for c, new in zip(doc.get("cubes") or [], texts):
        for i, r in enumerate(c.get("rules") or []):
            if isinstance(r, dict):
                r["rule"] = new[i]
            else:
                c["rules"][i] = new[i]


RIGHTS_PREFIX = "rule rights for all: [] = "


def rename_rights(r: object, model, op: dict) -> Optional[str]:
    """A rights rule's text after a rename (rules.py compile_rights wraps it the same way)."""
    from .renames import rename_rule
    if not isinstance(r, dict) or not isinstance(r.get("rule"), str) or not isinstance(r.get("cube"), str):
        return None
    full = rename_rule(RIGHTS_PREFIX + r["rule"], r["cube"], model, op, 1)
    return full[len(RIGHTS_PREFIX):] if full.startswith(RIGHTS_PREFIX) else r["rule"]


def _set_rule_texts(cube: dict, texts: Dict[int, str]) -> None:
    rules = cube.get("rules") or []
    for i, text in texts.items():
        if isinstance(rules[i], dict):
            rules[i]["rule"] = text
        else:
            rules[i] = text


def _add_cube_dimension(doc: dict, op: dict) -> dict:
    """restructure_cube add (Dec 6, docs/cube-restructure.md): the dimension goes last in the
    cube's stored dimensions (its place in the order people see is `order`), the cube records
    the element its cells go to (added_at), a flat dimension without a default gets that
    element as its default, and every other cube's rule reading the cube pins the dimension at
    `pin`, the element a read without it reads. Rule texts are rewritten against the model
    before the change. Returns what it replaced."""
    from .model import Model
    from .renames import pin_rule
    cube = _find(doc["cubes"], op["cube"], "cube")
    dim = _find(doc["dimensions"], op["dimension"], "dimension")
    model = Model.from_dict(copy.deepcopy(doc))
    fmt = 1 if doc.get("format") == 1 else 0
    was: dict = {"rules": {}, "order": copy.deepcopy(cube.get("order")), "added_at": copy.deepcopy(cube.get("added_at")),
                 "removed_at": copy.deepcopy(cube.get("removed_at")), "default": copy.deepcopy(dim.get("default"))}
    back = op.get("put_back")
    if back is not None:
        # Dec 7: the undo of a remove (revert, restore): the dimension back where it was, with
        # the rule texts, order, added_at, removed_at and default the remove replaced.
        for c in doc.get("cubes") or []:
            texts = (back.get("rules") or {}).get(c["name"])
            if texts:
                was["rules"][c["name"]] = {i: rule_text((c.get("rules") or [])[int(i)]) for i in texts}
                _set_rule_texts(c, {int(i): t for i, t in texts.items()})
        dims = list(cube["dimensions"])
        at = back.get("position")
        dims.insert(at if isinstance(at, int) and 0 <= at <= len(dims) else len(dims), dim["name"])
        cube["dimensions"] = dims
        for key, holder in (("order", cube), ("added_at", cube), ("removed_at", cube), ("default", dim)):
            if back.get(key) is None:
                holder.pop(key, None)
            else:
                holder[key] = copy.deepcopy(back[key])
        return was
    for c in doc.get("cubes") or []:
        if c is cube:
            continue
        old = {i: rule_text(r) for i, r in enumerate(c.get("rules") or [])}
        new = {i: pin_rule(t, c["name"], model, cube["name"], dim["name"], op["pin"], fmt) for i, t in old.items()}
        changed = {i: t for i, t in new.items() if t != old[i]}
        if changed:
            was["rules"][c["name"]] = {str(i): old[i] for i in changed}
            _set_rule_texts(c, changed)
    cube["dimensions"] = list(cube["dimensions"]) + [dim["name"]]
    cube["added_at"] = {**(cube.get("added_at") or {}), dim["name"]: op["at"]}
    gone = {k: v for k, v in (cube.get("removed_at") or {}).items() if normalise(k) != normalise(dim["name"])}
    if gone:
        cube["removed_at"] = gone
    else:
        cube.pop("removed_at", None)
    if op.get("order") is not None:
        cube["order"] = list(op["order"])
    elif cube.get("order"):
        cube["order"] = list(cube["order"]) + [dim["name"]]
    if op.get("default") and dim.get("default") is None:
        dim["default"] = op["at"]
    return was


def _remove_cube_dimension(doc: dict, op: dict) -> dict:
    """The undo of an add (revert, restore): the dimension out of the cube, keeping the cells at
    `keep`, and what the add replaced put back (op["put_back"]: rule texts, order, added_at, the
    dimension's default). Returns what it replaced, for an add that puts it back."""
    cube = _find(doc["cubes"], op["cube"], "cube")
    dim = _find(doc["dimensions"], op["dimension"], "dimension")
    position = next(i for i, d in enumerate(cube["dimensions"]) if normalise(d) == normalise(dim["name"]))
    out: dict = {"rules": {}, "order": copy.deepcopy(cube.get("order")), "added_at": copy.deepcopy(cube.get("added_at")),
                 "removed_at": copy.deepcopy(cube.get("removed_at")), "default": copy.deepcopy(dim.get("default")), "position": position}
    was = op.get("put_back")
    texts_of = (was.get("rules") if was is not None else op.get("rules")) or {}
    for c in doc.get("cubes") or []:
        texts = texts_of.get(c["name"])
        if texts:
            out["rules"][c["name"]] = {i: rule_text((c.get("rules") or [])[int(i)]) for i in texts}
            _set_rule_texts(c, {int(i): t for i, t in texts.items()})
    cube["dimensions"] = [d for d in cube["dimensions"] if normalise(d) != normalise(dim["name"])]
    if was is not None:
        for key, holder in (("order", cube), ("added_at", cube), ("removed_at", cube), ("default", dim)):
            if was.get(key) is None:
                holder.pop(key, None)
            else:
                holder[key] = copy.deepcopy(was[key])
        return out
    # restructure_cube remove (Dec 7): the cube keeps the cells on `keep`, and records it.
    if cube.get("order"):
        order = [d for d in cube["order"] if normalise(d) != normalise(dim["name"])]
        if order == cube["dimensions"]:
            cube.pop("order", None)
        else:
            cube["order"] = order
    added = {k: v for k, v in (cube.get("added_at") or {}).items() if normalise(k) != normalise(dim["name"])}
    if added:
        cube["added_at"] = added
    else:
        cube.pop("added_at", None)
    cube["removed_at"] = {**{k: v for k, v in (cube.get("removed_at") or {}).items() if normalise(k) != normalise(dim["name"])},
                          dim["name"]: op["keep"]}
    return out


def document_with(doc: dict, ops: List[dict]) -> dict:
    out = copy.deepcopy(doc)
    apply_all(out, ops)
    return out


def _renamed_dimension(h: dict) -> str:
    return h["dimension"]


def removed_object(op: dict) -> Optional[Tuple[Tuple[str, str, str], str, str]]:
    """What an operation takes away by name: the object it renames or deletes, as (kind, dimension,
    name) normalised, its label, and what it did to it (Dec 5, docs/cube-restructure.md B1)."""
    kind = op.get("op")
    if kind == "rename":
        k = op["kind"]
        dim = op.get("dimension") or "" if k in ("element", "attribute") else ""
        name, did = op["from"], f"renamed it to '{op['to']}'"
    elif kind == "delete_element":
        k, dim, name, did = "element", op["dimension"], op["element"], "deleted it"
    elif kind == "delete_attribute":
        k, dim, name, did = "attribute", op["dimension"], op["attribute"], "deleted it"
    elif kind == "delete_dimension":
        k, dim, name, did = "dimension", "", op["dimension"], "deleted it"
    elif kind == "delete_cube":
        k, dim, name, did = "cube", "", op["cube"], "deleted it"
    else:
        return None
    label = {"element": f"Element '{name}' of '{dim}'", "attribute": f"Attribute '{name}' of '{dim}'",
             "dimension": f"Dimension '{name}'"}.get(k, f"Cube '{name}'")
    return (k, normalise(dim), normalise(name)), label, did


def new_names(op: dict) -> List[Tuple[str, str, str]]:
    """The names an operation brings into the model, as (kind, dimension, name): what it adds, or
    what it renames to (Dec 5: a deleted object holding one of them gives it up first)."""
    kind = op.get("op")
    if kind == "add_cube":
        return [("cube", "", op["cube"])]
    if kind == "add_dimension":
        return [("dimension", "", op["dimension"])]
    if kind == "add_attribute":
        return [("attribute", op["dimension"], op["attribute"])]
    if kind == "add_elements":
        return [("element", op["dimension"], n) for n in added_names(op)]
    if kind == "rename" and op["kind"] in ("element", "attribute", "dimension", "cube"):
        return [(op["kind"], op.get("dimension") or "" if op["kind"] in ("element", "attribute") else "", op["to"])]
    return []


def undo_of(h: dict) -> Optional[dict]:
    """The operation that puts back what a committed operation (with its "was") replaced."""
    kind, was = h["op"], h.get("was")
    if kind in ("save_link", "delete_link"):
        if was is None:
            return {"op": "delete_link", "link": h["link"]}
        return {"op": "save_link", "link": h["link"], "definition": was}
    if kind in ("delete_attribute", "restore_attribute"):
        return {"op": "restore_attribute" if kind == "delete_attribute" else "delete_attribute", "dimension": h["dimension"], "attribute": h["attribute"]}
    if kind in ("delete_dimension", "restore_dimension"):
        return {"op": "restore_dimension" if kind == "delete_dimension" else "delete_dimension", "dimension": h["dimension"]}
    if kind in ("delete_cube", "restore_cube"):
        return {"op": "restore_cube" if kind == "delete_cube" else "delete_cube", "cube": h["cube"]}
    if kind == "delete_element":
        return {"op": "restore_element", "dimension": h["dimension"], "element": h["element"], **(was or {})}
    if kind == "restore_element":
        return {"op": "delete_element", "dimension": h["dimension"], "element": h["element"]}
    if kind == "move_element":
        back = {"op": kind, "dimension": h["dimension"], "element": h["element"], "from": h.get("to"), "to": h.get("from")}
        if h.get("from") is not None:
            back.update({"weight": (was or {}).get("weight"), "before": (was or {}).get("before")})
            if h.get("to") is not None and normalise(h["from"]) == normalise(h["to"]) and back["before"] is None:
                back["last"] = True  # it was last: a reweight's before None would keep the place it has now
        return back
    if kind in ("rename", "relink"):
        return {"op": kind, **({"link": h["link"]} if kind == "relink" else {}), "kind": h["kind"],
                **({"dimension": _renamed_dimension(h)} if h.get("dimension") else {}), "from": h["to"], "to": h["from"]}
    if kind == "add_cube_dimension":
        return {"op": "remove_cube_dimension", "cube": h["cube"], "dimension": h["dimension"], "keep": h["at"], "pin": h.get("pin"), "put_back": was}
    if kind == "remove_cube_dimension":
        back = h.get("was") or {}
        if "put_back" not in h or h.get("pin") is None:  # Dec 7: a remove (restructure_cube): the dimension back as it was
            return {"op": "add_cube_dimension", "cube": h["cube"], "dimension": h["dimension"], "at": h["keep"], "put_back": back}
        return {"op": "add_cube_dimension", "cube": h["cube"], "dimension": h["dimension"], "at": h["keep"], "pin": h["pin"],
                "order": back.get("order"), "default": back.get("default") is not None}  # a default the add recorded comes back
    if kind in ADD_OPS:
        return None  # kept until 8b can delete; revert empties their cells
    if kind in RIGHTS_OPS:
        where = {"role": h["role"], "cube": h["cube"], **({"slice": h["slice"]} if h.get("slice") else {})}
        if was is None:
            return {"op": "delete_rights", **where} if kind == "save_rights" else None
        return {"op": "save_rights", **{k: copy.deepcopy(v) for k, v in was.items()}}
    if kind in GRANT_OPS:
        base = {"dimension": h["dimension"], "role": h["role"], **grant_on(h)}
        if was is None:
            return {"op": "delete_grant", **base} if kind == "save_grant" else None
        return {"op": "save_grant", "dimension": h["dimension"], "role": was["role"], **grant_on(was), "right": was["right"]}
    if kind in SUBSET_OPS:
        if was is None:
            return {"op": "delete_subset", "dimension": h["dimension"], "subset": h["subset"]}
        return {"op": "save_subset", "dimension": h["dimension"], "subset": h["subset"], "definition": was}
    if kind in RULE_OPS:
        if was is None:
            return {"op": "delete_rule", "cube": h["cube"], "rule": h["rule"]} if kind == "save_rule" else None
        return {"op": "save_rule", "cube": h["cube"], "rule": h["rule"], "definition": was["definition"], "before": was["before"]}
    back = {"op": "set_metadata", "target": h["target"], "set": was}
    if retypes(back):
        back["round"] = True  # 8b.2: values written at the wider type are rounded back
    return back



# ----- a whole document as operations (8a.4b) ----------------------------------------------------

def without_null_labels(doc: dict) -> dict:
    """A document with null descriptions, units and settings left out, as if not given: an agent
    clearing one writes null, which the compiler would read as the text 'None'."""
    def drop(holder: object, keys: Tuple[str, ...]) -> None:
        if isinstance(holder, dict):
            for k in keys:
                if k in holder and holder[k] is None:
                    del holder[k]

    out = copy.deepcopy(doc)
    drop(out, ("description", "settings"))
    for d in out.get("dimensions") or [] if isinstance(out.get("dimensions"), list) else []:
        drop(d, ("description",))
        if isinstance(d, dict) and isinstance(d.get("elements"), dict):
            for meta in d["elements"].values():
                drop(meta, ("description", "unit"))
    for c in out.get("cubes") or [] if isinstance(out.get("cubes"), list) else []:
        drop(c, ("description",))
    return out


def _named(items: object) -> Dict[str, dict]:
    """A document list of named objects, by normalised name (the first of each name)."""
    out: Dict[str, dict] = {}
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out.setdefault(normalise(item["name"]), item)
    return out


def _doc_meta(dim: dict, name: str) -> dict:
    """An element's metadata in a document dimension, read only ({} when it has none)."""
    elements = dim.get("elements")
    if not isinstance(elements, dict):
        return {}
    meta = next((m for k, m in elements.items() if normalise(k) == normalise(name)), None)
    return meta if isinstance(meta, dict) else {}


def _weight_prefix(w: object) -> str:
    return {1: "", -1: "-", 0: "~"}[w] if isinstance(w, int) and not isinstance(w, bool) and w in (1, -1, 0) else f"*{w} "


def _rule_ops(cube: str, have: list, want: list) -> List[dict]:
    """save_rule and delete_rule operations that turn rule list `have` into `want`: deletes
    first, then from the last rule back, each one put before the rule after it."""
    if have == want:
        return []
    names = [rule_name(r) for r in want]
    if any(n is None for n in names) or any(rule_name(r) is None for r in have) \
            or len({normalise(n) for n in names}) != len(names):  # type: ignore[arg-type]
        return []  # not expressible as named rule changes: the check after refuses
    keep = {normalise(n) for n in names}  # type: ignore[arg-type]
    doc = {"cubes": [{"name": cube, "rules": copy.deepcopy(have)}]}
    rules = doc["cubes"][0]["rules"]
    ops: List[dict] = []
    for r in list(rules):
        if normalise(rule_name(r)) not in keep:  # type: ignore[arg-type]
            ops.append({"op": "delete_rule", "cube": cube, "rule": rule_name(r)})
            apply_to_document(doc, ops[-1])
    for i in range(len(want) - 1, -1, -1):
        name, after = names[i], names[i + 1] if i + 1 < len(want) else None
        at = _rule_at(rules, name)  # type: ignore[arg-type]
        if at is not None and rules[at] == want[i] and (after is None or (at + 1 < len(rules) and normalise(rule_name(rules[at + 1]) or "") == normalise(after))):
            continue
        ops.append({"op": "save_rule", "cube": cube, "rule": rule_name(rules[at]) if at is not None else name,
                    "definition": copy.deepcopy(want[i]), "before": after})
        apply_to_document(doc, ops[-1])
    return ops


def _dimension_ops(have: dict, want: dict, cur: dict, tgt: dict) -> List[dict]:
    """Operations that turn document dimension `have` into `want`, as far as additions can;
    `cur` and `tgt` are their compiled exports (export_api)."""
    name = cur["name"]
    ops: List[dict] = []
    if want.get("description") != have.get("description"):
        ops.append({"op": "set_metadata", "target": {"dimension": name}, "set": {"description": copy.deepcopy(want.get("description"))}})
    attrs, wanted = have.get("attributes"), want.get("attributes")
    if isinstance(wanted, dict):
        known = {normalise(k) for k in attrs} if isinstance(attrs, dict) else set()
        for k, v in wanted.items():
            if normalise(k) not in known:
                ops.append({"op": "add_attribute", "dimension": name, "attribute": " ".join(k.split()), "definition": copy.deepcopy(v)})
    # elements: new children of existing elements, new hierarchies, then standalone leaves
    existing = {normalise(e["name"]) for e in cur["elements"]}
    els = tgt["elements"]
    at = {normalise(e["name"]): i for i, e in enumerate(els)}
    new = {i for i, e in enumerate(els) if normalise(e["name"]) not in existing}
    placed: set = set()

    def subtree(i: int, depth: int, w: object, seen: Tuple[int, ...]) -> List[str]:
        out = ["  " * depth + _weight_prefix(w) + els[i]["name"]]
        for c, cw in els[i]["children"]:
            if c not in seen:
                out += subtree(c, depth + 1, cw, seen + (c,))
        return out

    def adding(lines: List[str], **where: object) -> None:
        meta = {}
        for line in lines:
            n = outline_name(line)
            if normalise(n) in existing or normalise(n) in placed:
                continue
            placed.add(normalise(n))
            m = _doc_meta(want, n)
            if m:
                meta[next((k for k in want["elements"] if normalise(k) == normalise(n)), n)] = copy.deepcopy(m)
        ops.append({"op": "add_elements", "dimension": name, "under": where.get("under"), "hierarchy": where.get("hierarchy"),
                    "elements": lines, "metadata": meta or None, "after": where.get("after")})

    for e in cur["elements"]:
        if normalise(e["name"]) not in at:
            continue  # gone from the document: the check after refuses it
        te = els[at[normalise(e["name"])]]
        groups: List[Tuple[Optional[str], List[str]]] = []
        run: List[str] = []
        prev: Optional[str] = None
        for c, w in te["children"]:
            if c in new:
                run += subtree(c, 0, w, (c,))
            else:
                if run:
                    groups.append((prev, run))
                    run = []
                prev = els[c]["name"]
        if run:
            groups.append((None, run))
        for after, lines in groups:
            adding(lines, under=te["name"], after=after)
    have_h = {normalise(h) for h, _ in cur["hierarchies"]}
    outlines = want.get("hierarchies") if isinstance(want.get("hierarchies"), dict) else {}
    for h, root in tgt["hierarchies"]:
        if normalise(h) in have_h:
            continue
        lines = next((v for k, v in outlines.items() if normalise(k) == normalise(h)), None)  # type: ignore[union-attr]
        if not (isinstance(lines, list) and all(isinstance(x, str) for x in lines)):
            lines = subtree(root, 0, 1, (root,))
        adding([x.rstrip() for x in lines if x.strip()], hierarchy=h)
    alone = [e["name"] for i, e in enumerate(els) if i in new and normalise(e["name"]) not in placed and not e["children"] and not e["parents"]]
    if alone:
        adding(alone)
    # labels of existing elements: description, unit and format set, aliases only added
    for e in cur["elements"]:
        old, now = _doc_meta(have, e["name"]), _doc_meta(want, e["name"])
        change = {k: copy.deepcopy(now.get(k)) for k in ("description", "unit", "format") if now.get(k) != old.get(k)}
        if now.get("aliases") != old.get("aliases"):
            was, aliases = old.get("aliases") or [], now.get("aliases") or []
            if isinstance(aliases, list) and all(isinstance(a, str) for a in aliases) \
                    and {normalise(a) for a in was if isinstance(a, str)} <= {normalise(a) for a in aliases}:
                change["aliases"] = list(aliases)
        if change:
            ops.append({"op": "set_metadata", "target": {"dimension": name, "element": e["name"]}, "set": change})
    # subsets: deleted, then saved (a new one goes last, a replaced one keeps its place)
    subsets = have.get("subsets") if isinstance(have.get("subsets"), dict) else {}
    wanted = want.get("subsets") if isinstance(want.get("subsets"), dict) else {}
    for k in subsets:  # type: ignore[union-attr]
        if not any(normalise(k) == normalise(w) for w in wanted):  # type: ignore[union-attr]
            ops.append({"op": "delete_subset", "dimension": name, "subset": k})
    for k, v in wanted.items():  # type: ignore[union-attr]
        same = next((s for s in subsets if normalise(s) == normalise(k)), None)  # type: ignore[union-attr]
        if same is None or subsets[same] != v or same != " ".join(k.split()):  # type: ignore[index]
            ops.append({"op": "save_subset", "dimension": name, "subset": " ".join(k.split()), "definition": copy.deepcopy(v)})
    return ops


def document_ops(have: dict, want: dict, cur: dict, tgt: dict) -> List[dict]:
    """The structure operations that turn model document `have` into `want`, as far as
    additions and label changes can: `cur` and `tgt` are their compiled exports (export_api).
    What they cannot express is left out; comparing the result with `want` compiled finds it."""
    ops: List[dict] = []
    change = {k: copy.deepcopy(want.get(k)) for k in ("description", "settings") if want.get(k) != have.get(k)}
    if change:
        ops.append({"op": "set_metadata", "target": {}, "set": change})
    dims, cur_dims, tgt_dims = _named(have.get("dimensions")), _named(cur["dimensions"]), _named(tgt["dimensions"])
    for key, d in _named(want.get("dimensions")).items():
        if key not in dims:
            ops.append({"op": "add_dimension", "dimension": " ".join(d["name"].split()), "definition": copy.deepcopy(d)})
        elif key in cur_dims and key in tgt_dims:
            ops += _dimension_ops(dims[key], d, cur_dims[key], tgt_dims[key])
            ops += _grant_ops(cur_dims[key]["name"], dims[key].get("grants"), d.get("grants"))
    cubes, cur_cubes = _named(have.get("cubes")), _named(cur["cubes"])
    for key, c in _named(want.get("cubes")).items():
        if key not in cubes:
            ops.append({"op": "add_cube", "cube": " ".join(c["name"].split()), "definition": copy.deepcopy(c)})
            continue
        name = cur_cubes[key]["name"] if key in cur_cubes else cubes[key]["name"]
        if c.get("description") != cubes[key].get("description"):
            ops.append({"op": "set_metadata", "target": {"cube": name}, "set": {"description": copy.deepcopy(c.get("description"))}})
        if c.get("default_format") != cubes[key].get("default_format"):
            ops.append({"op": "set_metadata", "target": {"cube": name}, "set": {"default_format": copy.deepcopy(c.get("default_format"))}})
        have_rules, want_rules = cubes[key].get("rules") or [], c.get("rules") or []
        if isinstance(have_rules, list) and isinstance(want_rules, list):
            ops += _rule_ops(name, have_rules, want_rules)
    ops += _rights_ops(have.get("rights"), want.get("rights"))
    return ops


def _rights_ops(have: object, want: object) -> List[dict]:
    """Security step 4a: the rights rules a document gains, changes and loses."""
    def keyed(rights: object) -> Dict[tuple, dict]:
        out: Dict[tuple, dict] = {}
        for r in rights if isinstance(rights, list) else []:
            if isinstance(r, dict) and isinstance(r.get("role"), str) and isinstance(r.get("cube"), str):
                out.setdefault(rights_key(r), r)
        return out

    old, new = keyed(have), keyed(want)
    ops: List[dict] = []
    for k, r in old.items():
        if k not in new:
            ops.append({"op": "delete_rights", "role": r["role"], "cube": r["cube"], **({"slice": copy.deepcopy(r["slice"])} if r.get("slice") else {})})
    for k, r in new.items():
        if k not in old or old[k] != r:
            ops.append({"op": "save_rights", "role": " ".join(r["role"].split()), "cube": r["cube"],
                        **({"slice": copy.deepcopy(r["slice"])} if r.get("slice") else {}), "rule": r.get("rule"),
                        **({"deciders": copy.deepcopy(r["deciders"])} if r.get("deciders") else {})})
    return ops


def _grant_ops(dim: str, have: object, want: object) -> List[dict]:
    """Security step 1a: the grants a dimension gains, changes and loses between two documents."""
    def keyed(grants: object) -> Dict[tuple, dict]:
        out: Dict[tuple, dict] = {}
        for g in grants if isinstance(grants, list) else []:
            if isinstance(g, dict) and isinstance(g.get("role"), str) and not ("element" in g and "subset" in g):
                out.setdefault((normalise(g["role"]), *grant_target(g)), g)
        return out

    old, new = keyed(have), keyed(want)
    ops: List[dict] = []
    for k, g in old.items():
        if k not in new:
            ops.append({"op": "delete_grant", "dimension": dim, "role": g["role"], **grant_on(g)})
    for k, g in new.items():
        if k not in old or old[k].get("right") != g.get("right"):
            ops.append({"op": "save_grant", "dimension": dim, "role": " ".join(g["role"].split()), **grant_on(g), "right": g.get("right")})
    return ops


def _named_dimension(d: dict) -> dict:
    """An export_api dimension with element ids as names, so two compiles compare by name."""
    names = [e["name"] for e in d["elements"]]
    out = {k: v for k, v in d.items() if k not in ("elements", "subsets")}
    out["hierarchies"] = [[h, names[r]] for h, r in d["hierarchies"]]
    out["default"] = None if d.get("default") is None else names[d["default"]]
    if d.get("closed_through") is not None:
        out["closed_through"] = names[d["closed_through"]]
    out["elements"] = {normalise(e["name"]): {**e, "children": [[names[c], w] for c, w in e["children"]],
                                              "parents": [[names[p], w] for p, w in e["parents"]]} for e in d["elements"]}
    out["subsets"] = {normalise(s["name"]): {k: s.get(k) for k in ("name", "description", "scope", "owner", "spec")}
                      for s in d["subsets"] if not s["standard"]}
    return out


def _order_differs(have: List[str], want: List[str]) -> bool:
    """Whether the names both lists hold come in another order."""
    h, w = set(have), set(want)
    return [n for n in have if n in w] != [n for n in want if n in h]


def export_differences(have: Tuple[dict, dict], want: Tuple[dict, dict]) -> List[str]:
    """What differs between two compiled models, each given as (export_api, export_model), named
    for an agent by name (ids aside), in the order `want` lists things. Empty when they are equal."""
    if have == want:
        return []
    out: List[str] = []

    def note(label: str) -> None:
        if label not in out:
            out.append(label)

    (ha, hm), (wa, wm) = have, want
    for k in ("name", "description", "settings"):
        if ha.get(k) != wa.get(k):
            note(f"the model's {k}")
    hd = {normalise(d["name"]): _named_dimension(d) for d in ha["dimensions"]}
    wd = {normalise(d["name"]): _named_dimension(d) for d in wa["dimensions"]}
    for key, d in wd.items():
        dname, h = d["name"], hd.get(key)
        if h is None:
            note(f"dimension '{dname}'")
            continue
        for k in list(d) + [k for k in h if k not in d]:
            if k not in ("elements", "subsets") and d.get(k) != h.get(k):
                note(f"dimension '{dname}': {k}")
        for n in list(d["elements"]) + [n for n in h["elements"] if n not in d["elements"]]:
            if d["elements"].get(n) != h["elements"].get(n):
                note(f"element '{(d['elements'].get(n) or h['elements'][n])['name']}' of '{dname}'")
        if _order_differs(list(h["elements"]), list(d["elements"])):
            note(f"dimension '{dname}': element order")
        for n in list(d["subsets"]) + [n for n in h["subsets"] if n not in d["subsets"]]:
            if d["subsets"].get(n) != h["subsets"].get(n):
                note(f"subset '{(d['subsets'].get(n) or h['subsets'][n])['name']}' of '{dname}'")
        if _order_differs(list(h["subsets"]), list(d["subsets"])):
            note(f"dimension '{dname}': subset order")
    for key, h in hd.items():
        if key not in wd:
            note(f"dimension '{h['name']}'")
    if _order_differs(list(hd), list(wd)):
        note("the dimensions' order")
    hn, wn = [d["name"] for d in ha["dimensions"]], [d["name"] for d in wa["dimensions"]]

    def cube(c: dict, names: List[str]) -> dict:
        return {**c, "dims": [names[i] for i in c["dims"]], **({"of": names[c["of"]]} if isinstance(c.get("of"), int) else {})}

    hc = {normalise(c["name"]): cube(c, hn) for c in ha["cubes"]}
    wc = {normalise(c["name"]): cube(c, wn) for c in wa["cubes"]}
    for key in list(wc) + [k for k in hc if k not in wc]:
        if wc.get(key) != hc.get(key):
            note(f"cube '{(wc.get(key) or hc[key])['name']}'")
    if _order_differs(list(hc), list(wc)):
        note("the cubes' order")
    if not out:  # the same by name: ids or the engine's view differ
        hd2, hc2 = _named(hm["dims"]), _named(hm["cubes"])
        for d in wm["dims"]:
            if hd2.get(normalise(d["name"])) != d:
                note(f"dimension '{d['name']}'")
        for c in wm["cubes"]:
            if hc2.get(normalise(c["name"])) != c:
                note(f"cube '{c['name']}'")
        if not out:
            note("the model")
    return out


# ----- many moves in one pass (bulk moves, Nov 26) ---------------------------------------------
# A load that moves thousands of elements makes a run of move_element operations. Applied one by
# one, each scans and splices the dimension's outlines (quadratic). _move_run applies a run in one
# pass with the same result: the outlines as trees with an index of names, the consolidations as
# linked children, written back once. It handles the moves a load makes (from and to, or to only,
# with a weight); anything else, or an outline it cannot mirror exactly (blank lines, uneven
# indents, a name listed twice), makes it give up before changing anything, and the run is
# applied one by one as before.


class _OneByOne(Exception):
    """The run is applied one move at a time instead."""


class _Node:
    __slots__ = ("raw", "parent", "prev", "next", "first", "last")

    def __init__(self, raw: str) -> None:
        self.raw, self.parent, self.prev, self.next, self.first, self.last = raw, None, None, None, None, None


def _unlink(n: _Node) -> None:
    p = n.parent
    if n.prev is not None:
        n.prev.next = n.next
    else:
        p.first = n.next
    if n.next is not None:
        n.next.prev = n.prev
    else:
        p.last = n.prev
    n.parent = n.prev = n.next = None


def _insert_before(b: _Node, n: _Node) -> None:
    n.parent, n.prev, n.next = b.parent, b.prev, b
    if b.prev is not None:
        b.prev.next = n
    else:
        b.parent.first = n
    b.prev = n


def _append(p: _Node, n: _Node) -> None:
    n.parent, n.prev, n.next = p, p.last, None
    if p.last is not None:
        p.last.next = n
    else:
        p.first = n
    p.last = n


def _subtree(n: _Node):
    yield n
    c = n.first
    while c is not None:
        yield from _subtree(c)
        c = c.next


def _lines_of(n: _Node, depth: int, out: List[str]) -> None:
    """The node's outline lines (and those under it), `depth` levels in."""
    stack = [(n, depth)]
    while stack:
        node, d = stack.pop()
        out.append("  " * d + node.raw)
        kids = []
        c = node.first
        while c is not None:
            kids.append(c)
            c = c.next
        stack.extend((k, d + 1) for k in reversed(kids))


class _Children:
    """A consolidation's children as a linked list, keeping its form (dict or list)."""

    def __init__(self, children: object) -> None:
        self.form_dict = isinstance(children, dict)
        self.items: Dict[str, list] = {}  # normalised name -> [entry, prev key, next key]
        self.head = self.tail = None
        if not isinstance(children, (dict, list)):
            raise _OneByOne()
        for c in (children.items() if isinstance(children, dict) else children):
            if not isinstance(c, (str, tuple)) and not (isinstance(c, list) and c and isinstance(c[0], str)):
                raise _OneByOne()
            name = c if isinstance(c, str) else str(c[0])
            key = normalise(name)
            if key in self.items:
                raise _OneByOne()
            self.items[key] = [c, self.tail, None]
            if self.tail is not None:
                self.items[self.tail][2] = key
            else:
                self.head = key
            self.tail = key

    def remove(self, key: str) -> None:
        _, prev, nxt = self.items.pop(key)
        if prev is not None:
            self.items[prev][2] = nxt
        else:
            self.head = nxt
        if nxt is not None:
            self.items[nxt][1] = prev
        else:
            self.tail = prev

    def add(self, entry: object, before: Optional[str] = None) -> None:
        """Add last, or before the child named `before` if it is one."""
        key = normalise(entry if isinstance(entry, str) else str(entry[0]))  # type: ignore[index]
        if key in self.items:
            raise _OneByOne()
        b = normalise(before) if before is not None else None
        if b is not None and b in self.items:
            prev = self.items[b][1]
            self.items[key] = [entry, prev, b]
            self.items[b][1] = key
            if prev is not None:
                self.items[prev][2] = key
            else:
                self.head = key
            return
        self.items[key] = [entry, self.tail, None]
        if self.tail is not None:
            self.items[self.tail][2] = key
        else:
            self.head = key
        self.tail = key

    def written(self) -> object:
        out = []
        key = self.head
        while key is not None:
            out.append(self.items[key][0])
            key = self.items[key][2]
        return {c[0]: c[1] for c in out} if self.form_dict else out  # type: ignore[index]


def _move_run(dim: dict, ops: List[dict]) -> List[Optional[dict]]:
    """Apply a run of move_element operations on one dimension as _move would one by one, in one
    pass; returns what each replaced. Raises _OneByOne, changing nothing, when it cannot."""
    for op in ops:
        if op.get("last") or op.get("to") is None or op.get("element") is None \
                or (op.get("from") is not None and normalise(op["from"]) == normalise(op["to"])):
            raise _OneByOne()
    hierarchies = dim.get("hierarchies") if isinstance(dim.get("hierarchies"), dict) else {}
    index: Dict[str, List[_Node]] = {}
    tops: Dict[str, _Node] = {}
    for h, outline in hierarchies.items():
        if not isinstance(outline, list):
            raise _OneByOne()
        top = tops[h] = _Node("")
        stack: List[Tuple[int, _Node]] = [(-1, top)]
        for line in outline:
            if not isinstance(line, str) or not line.strip():
                raise _OneByOne()
            raw = line.lstrip(" ")
            d = (len(line) - len(raw)) // 2
            if len(line) - len(raw) != 2 * d or d > stack[-1][0] + 1:
                raise _OneByOne()
            while stack[-1][0] >= d:
                stack.pop()
            node = _Node(raw)
            _append(stack[-1][1], node)
            index.setdefault(normalise(outline_name(raw)), []).append(node)
            stack.append((d, node))
    cons_in = dim.get("consolidations")
    if cons_in is not None and not isinstance(cons_in, dict):
        raise _OneByOne()
    cons: Dict[str, _Children] = {}
    keys: Dict[str, str] = {}  # normalised -> the key as written
    for k, children in (cons_in or {}).items():
        if normalise(k) in keys:
            raise _OneByOne()
        keys[normalise(k)] = k
        cons[k] = _Children(children)
    cons_made = cons_in is not None

    def one(key: str) -> Optional[_Node]:
        nodes = index.get(key) or []
        if len(nodes) > 1:
            raise _OneByOne()
        return nodes[0] if nodes else None

    # A block taken out of an outline is out of the index until it goes back into one: the
    # outlines are what one by one searches.
    def drop(n: _Node) -> None:
        for x in _subtree(n):
            index[normalise(outline_name(x.raw))].remove(x)

    def add(n: _Node) -> None:
        for x in _subtree(n):
            index.setdefault(normalise(outline_name(x.raw)), []).append(x)

    def keep_children(block: _Node) -> None:
        nonlocal cons_made
        if block.first is None:
            return
        lines: List[str] = []
        _lines_of(block, 0, lines)
        _, nested = _consolidations_of(lines)
        for parent, kids in nested.items():
            if normalise(parent) not in keys:
                keys[normalise(parent)] = parent
                cons[parent] = _Children(kids)
                cons_made = True

    out: List[Optional[dict]] = []
    for op in ops:
        el, frm, to, before_op = op["element"], op.get("from"), op["to"], op.get("before")
        ek = normalise(el)
        was, block = None, None
        if frm is not None:
            found, weight, before = False, None, None
            p, e = one(normalise(frm)), one(ek)
            if p is not None and e is not None and e.parent is p:
                found, weight = True, _weight_of(e.raw)
                before = outline_name(e.next.raw) if e.next is not None else None
                block = e
                _unlink(e)
                drop(e)
            key = keys.get(normalise(frm))
            if key is not None and ek in cons[key].items:
                if not found:
                    c = cons[key].items[ek][0]
                    found, weight = True, (1 if isinstance(c, str) else c[1])
                    nxt = cons[key].items[ek][2]
                    before = None if nxt is None else (lambda c2: c2 if isinstance(c2, str) else str(c2[0]))(cons[key].items[nxt][0])
                cons[key].remove(ek)
            if not found:
                raise _OneByOne()  # one by one gives the error
            was = {"weight": weight, "before": before}
        weight = op["weight"] if op.get("weight") is not None else (was["weight"] if was else 1)
        head = _weight_prefix(weight) + (outline_name(block.raw) if block is not None else el)
        in_outline = listed = False
        p = one(normalise(to))
        if p is not None and p.first is not None:
            if block is None:
                block = _Node(head)
            else:
                block.raw = head
            b = one(normalise(before_op)) if before_op is not None else None
            if b is not None and b.parent is p:
                _insert_before(b, block)
            else:
                _append(p, block)
            add(block)
            in_outline = listed = True
        key = keys.get(normalise(to))
        if key is not None:
            name = outline_name(head)
            cons[key].add((name, weight) if cons[key].form_dict else (name if weight == 1 else [name, weight]), before_op)
            listed = True
        if not listed:
            keys[normalise(to)] = to
            cons[to] = _Children([outline_name(head) if weight == 1 else [outline_name(head), weight]])
            cons_made = True
        if not in_outline and block is not None:
            keep_children(block)
        out.append(was)
    for h, top in tops.items():
        lines: List[str] = []
        c = top.first
        while c is not None:
            _lines_of(c, 0, lines)
            c = c.next
        hierarchies[h] = lines
    if cons_made:
        dim["consolidations"] = {k: c.written() for k, c in cons.items()}
    return out


# Runs shorter than this go one by one (the pass costs a parse of the dimension).
MOVE_RUN = 8
# Runs of adds shorter than this go one by one.
ADD_RUN = 8
# Dec 8: a load's runs of adds or moves this long or longer are made in one rebuild (api.py
# _add_many, _move_many), not one each; the document's one-pass edit keeps ADD_RUN and MOVE_RUN.
LOAD_RUN = 2


def _add_run(dim: dict, ops: Sequence[dict]) -> None:
    """A run of add_elements operations under existing totals (a load's, batched adds, Nov 26) in
    one pass over each outline, with the same result as _add_to_document for each in turn: each
    total's new lines go at the end of its subtree, in every outline that lists its children,
    in the order the operations give them (a total nested in another closes first, as it does
    when added one by one). A total no outline lists children of gets them in consolidations.
    Raises _OneByOne for what it does not handle (after, a new hierarchy, standalone leaves)."""
    if any(o.get("hierarchy") is not None or o.get("under") is None or o.get("after") is not None for o in ops):
        raise _OneByOne()
    unders = {normalise(o["under"]) for o in ops}
    added = {normalise(n) for o in ops for n in added_names(o)} & unders
    if added:  # under a total the run itself adds (not one it only lists again by name)
        listed = {normalise(outline_name(line)) for outline in (dim.get("hierarchies") or {}).values() for line in outline if line.strip()}
        cons = dim.get("consolidations") if isinstance(dim.get("consolidations"), dict) else {}
        listed |= {normalise(k) for k in cons}
        for kids in cons.values():
            listed |= {normalise(k if isinstance(k, str) else str(k[0])) for k in (kids if isinstance(kids, (list, dict)) else [])}
        elements = dim.get("elements")
        listed |= {normalise(e) for e in (elements if isinstance(elements, (list, dict)) else [])}
        if added - listed:
            raise _OneByOne()
    want: Dict[str, List[str]] = {}
    for o in ops:
        want.setdefault(normalise(o["under"]), []).extend(line for line in o["elements"] if line.strip())
    placed: set = set()
    for name, outline in list((dim.get("hierarchies") or {}).items()):
        out: List[str] = []
        stack: List[tuple] = []  # (total, depth, index of its line)

        def close(at: int, depth: int) -> None:
            while stack and depth <= stack[-1][1]:
                key, d, start = stack.pop()
                if at > start + 1:  # it lists children here
                    out.extend(" " * (2 * (d + 1)) + line for line in want[key])
                    placed.add(key)

        for i, line in enumerate(outline):
            if line.strip():
                d = outline_depth(line)
                close(i, d)
                key = normalise(outline_name(line))
                if key in want and all(k != key for k, _, _ in stack):
                    stack.append((key, d, i))
            out.append(line)
        close(len(outline), -1)
        dim["hierarchies"][name] = out
    rest = [o for o in ops if normalise(o["under"]) not in placed]
    if rest:  # totals no outline lists children of: in consolidations, as _into_consolidations, keys found through one index
        cons = dim.get("consolidations")
        if not isinstance(cons, dict):
            cons = dim["consolidations"] = {}
        keys: Dict[str, str] = {}
        for k in cons:
            keys.setdefault(normalise(k), k)
        for o in rest:
            top, nested = _consolidations_of([line for line in o["elements"] if line.strip()])
            key = keys.get(normalise(o["under"]), o["under"])
            children = cons.get(key)
            if isinstance(children, dict):
                for n, w in top:
                    children[n] = w
            elif isinstance(children, list):
                children.extend(top)
            else:
                cons[key] = list(top)
            keys.setdefault(normalise(key), key)
            for parent, kids in nested.items():
                keys.setdefault(normalise(parent), parent)
                cons[parent] = kids
    for o in ops:
        for n, meta in (o.get("metadata") or {}).items():
            _element_meta(dim, n).update(copy.deepcopy(meta))



def apply_all(doc: dict, ops: Sequence[dict]) -> List[Optional[dict]]:
    """apply_to_document for each operation in order, with runs of moves in one dimension done in
    one pass where they can be; returns what each replaced."""
    out: List[Optional[dict]] = []
    i = 0
    while i < len(ops):
        op = ops[i]
        j = i
        if op["op"] == "move_element":
            while j < len(ops) and ops[j]["op"] == "move_element" and normalise(ops[j]["dimension"]) == normalise(op["dimension"]):
                j += 1
        elif op["op"] == "add_elements":
            under = lambda o: o["op"] == "add_elements" and o.get("under") is not None and o.get("hierarchy") is None and o.get("after") is None  # noqa: E731
            while j < len(ops) and under(ops[j]) and normalise(ops[j]["dimension"]) == normalise(op["dimension"]):
                j += 1
            if j - i >= ADD_RUN:
                dim = _find(doc["dimensions"], op["dimension"], "dimension")
                saved = copy.deepcopy(dim)
                try:
                    _add_run(dim, ops[i:j])
                    out += [None] * (j - i)
                    i = j
                    continue
                except _OneByOne:
                    dim.clear()
                    dim.update(saved)
                out += [apply_to_document(doc, o) for o in ops[i:j]]
                i = j
                continue
        if op["op"] == "move_element" and j - i >= MOVE_RUN:
            dim = _find(doc["dimensions"], op["dimension"], "dimension")
            saved = copy.deepcopy(dim)
            try:
                out += _move_run(dim, [{k: v for k, v in o.items() if k != "was"} for o in ops[i:j]])
                i = j
                continue
            except _OneByOne:
                dim.clear()
                dim.update(saved)
            out += [apply_to_document(doc, o) for o in ops[i:j]]
            i = j
            continue
        out.append(apply_to_document(doc, op))
        i += 1
    return out
