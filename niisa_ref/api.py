# SPDX-License-Identifier: AGPL-3.0-only
"""The agent API: the design doc's thirteen operations over the reference engine (Stage 1).

Every operation takes and returns plain JSON-shaped values, so the MCP server is a thin
adapter. Cells are given as {dimension: element}; a dimension left out means its top element
(the root of its first hierarchy, or its only element). Fixed-point values are exact decimal
strings and float values are numbers. Every response states its context: cube, base or
sandbox, and the base version read. Text cells (type text) read and write as JSON strings; the
empty string clears one. Every error carries the problem, the valid options and a
suggested correction (see errors.NiisaError).

State: the base is an IncrementalEngine with a version that rises on each commit. A sandbox
is an ordered set of input writes over its own engine, built from the base inputs when it
branches or is refreshed. Diff, refresh and commit work from those writes.

Stage 1 limits, stated in responses where they apply:
- The model format has no validation rules yet, so validate_sandbox checks that every write
  is still a valid input and that the sandbox is current with the base.
- There is no transaction store, so drill_through returns the input leaf cells under a cell.
"""

from __future__ import annotations

from contextvars import ContextVar
import copy
import itertools
import math
import os
import json
from dataclasses import dataclass, field
from pathlib import Path
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from . import dimload
from .errors import DataError, ModelError, NiisaError, StructureError, closest
from .grants import (PRINCIPAL, VIEWER, cell_level, cube_levels, first_seen, hides_attribute, hides_cube, hides_dimension, limited, reads_cube, resolve_seen, seen_names,
                     seen_outline, seen_parents, sees)
from .formats import DEFAULT_LOCALE, FORMAT_OPTIONS, FORMAT_SUGGESTION, LOCALES, display, display_date, format_problem
from .evaluator import DECIMAL_CONTEXT, Evaluator, rule_condition
from .incremental import IncrementalEngine
from .model import MIN_STORE_SCALE, STORE_DIGITS, Coord, Cube, Dimension, Model, NumericType, attribute_cube_name, outline_dimension, default_name, input_cube_name, is_system_name, normalise, SYSTEM_PREFIX, parse_weight, weight_text
from .ledger import ledger_of_model, moved_elements, structure_changes
from .renames import Renames, Translate, renames_of
from .structure import (ADD_OPS, LOAD_RUN, METADATA_FIELDS, SUBSET_OPS, added_names, apply_all, apply_to_document, changes_model, document_ops, document_with,
                        export_differences, without_null_labels, new_names, op_key, op_label, outline_depth, outline_name, removed_object, retyped, retypes, rule_name, target_kind, undo_of)
from .subsets import (WHERE_OPS, Subset, define_subset, find_subset, members, parse_where, private_key, subset_kind, subset_label,
                      where_filter)

CellKey = Tuple[str, Coord]  # (cube name, coordinate)
SPREAD_METHODS = ["proportional", "equal", "repeat", "last_pattern"]
PARENTS_SHOWN = 10  # search_elements lists at most this many parents of an element
MAX_COPY_CELLS = 200_000  # copy_slice writes at most this many cells in one call
OUTLINE_LIMIT = 60  # describe_model shows whole hierarchies for dimensions up to this many elements
DIMENSION_OUTLINE_LIMIT = 500  # ... and up to this many when asked for one dimension
WRITE_ECHO_LIMIT = 10  # write_cells lists the cells it wrote only up to this many
WRITE_MODES = ["set", "add", "scale"]
MAX_SPREAD_CELLS = 10_000
MAX_ROWS = 200
MAX_COLUMNS = 20



# ----- naming rules (stage plan, Nov 26) -----------------------------------------------------
# Names are tidied on the way in (runs of spaces, tabs and line breaks become one space; outer
# spaces go). New names are also checked: not empty, not starting with '#_' (kept for the names
# niisa makes), at most NAME_LIMIT characters. Names a model already has keep working.
NAME_LIMIT = 255


def _model_names(model: Model) -> List[Tuple[str, str, str]]:
    """(what, owning dimension or '', name) for every name a person gave, in model order."""
    out: List[Tuple[str, str, str]] = []
    for dim in model.dimensions.values():
        if dim.deleted or is_system_name(dim.name):
            continue
        out.append(("dimension", "", dim.name))
        out += [("hierarchy", dim.name, h) for h in dim.hierarchies]
        out += [("element", dim.name, e.name) for e in dim.elements if not e.deleted]
        out += [("attribute", dim.name, a) for a in dim.live_attributes()]
    out += [("cube", "", c.name) for c in model.cubes.values() if c.kind in ("model", "link") and not c.deleted]
    return out


def name_problem(what: str, owner: str, name: str) -> Optional[Tuple[str, str]]:
    """Why a new name is refused, with what to do, or None."""
    shown = repr(name if len(name) <= 40 else name[:40] + "…")
    label = f"{what.capitalize()} {shown}" + (f" of dimension '{owner}'" if owner else "")
    if not name.strip():
        return (f"{'An' if what[0] in 'aeiou' else 'A'} {what}" + (f" of dimension '{owner}'" if owner else "") + " has an empty name.",
                "Give every name at least one letter, digit or sign; blank names are refused.")
    if is_system_name(name):
        return (f"{label} starts with '{SYSTEM_PREFIX}', which is reserved for the names niisa generates.",
                f"Choose a name that does not start with '{SYSTEM_PREFIX}'.")
    if len(name) > NAME_LIMIT:
        return (f"{label} is {len(name)} characters long; names are at most {NAME_LIMIT}.",
                "Shorten it; a description or a text attribute can hold the longer text.")
    depth = 0
    for ch in name:
        depth += {"[": 1, "]": -1}.get(ch, 0)
        if depth < 0:
            break
    if depth != 0 or (name.startswith("[") and name.endswith("]")) or (name.startswith("{") and name.endswith("}")):
        return (f"{label} has brackets a rule would read as its own: square brackets that do not pair up, or a name wholly in [ ] or {{ }}.",
                "Use round brackets, or pair the square ones inside the name, as in 'Plan [draft] 2027'.")
    return None


def check_new_names(old: Model, new: Model) -> None:
    """Refuse the first name `new` has that `old` does not and the naming rules refuse."""
    had = {(w, normalise(o), normalise(n)) for w, o, n in _model_names(old)}
    for what, owner, name in _model_names(new):
        if (what, normalise(owner), normalise(name)) in had:
            continue
        problem = name_problem(what, owner, name)
        if problem:
            raise StructureError(problem[0], [], problem[1])

class ApiError(NiisaError):
    """A request the API cannot carry out as given."""


DELETED = "#deleted"  # 8b: the op_id of the clears a delete_element makes
RETYPED = "#retyped"  # 8b.2: the op_id of the values a type change rounds
GROWN = "#grown"  # 8b.2: the op_id of the inputs a leaf becoming a total moves or clears
KEPT = "#kept"  # Dec 5 (G3): the op_id of a total's values kept as its inputs when it becomes a leaf
SUMMED = "#summed"  # Dec 8: the op_id of the cells a remove with keep sum makes


@dataclass
class _Write:
    value: Optional[Decimal]
    op_id: Optional[str]
    # Dec 8 (load back directly): a number a revert or restore brought back past a remove; the
    # Rust server keeps those in the sandbox's engine, not its writes: counted, not listed.
    brought: bool = False
    # Dec 8 (restructure_cube remove keep sum): a cell the remove summed over the dimension; worked
    # out again from the base each time the sandbox is built, counted, not listed (as in Rust).
    summed: bool = False


# Operations that change which elements are under which, beyond what _Outlines follows: after
# one, the dimension (all of them, for a rename) is read from the document again when next asked.
_OUTLINE_RESETS = {"delete_element", "restore_element", "rename", "delete_dimension", "restore_dimension", "add_dimension"}


class _Outlines:
    """Dec 6 (G4): each dimension's children as a sandbox's operations leave them, step by step:
    the base model's, then add_elements and move_element applied as changes (children added and
    taken away, by name). After any other operation that changes an outline the dimension is
    built from the document as the operations so far leave it, once, and followed from there.
    So a load's thousands of adds and moves cost a constant each, never a rebuild each."""

    def __init__(self, base: Model, document: Optional[dict], ops: Sequence[dict]):
        self.ops = ops
        self.base = {normalise(n): d for n, d in base.dimensions.items()}
        self.base_ok = True  # until a rename: names in later operations may not be the base's
        self.document = document
        self.doc: Optional[dict] = None
        self.upto = 0
        # followed dimensions: (source, children added, children taken away, elements made)
        self.dims: Dict[str, Tuple[Optional[Dimension], Dict[str, Set[str]], Dict[str, Set[str]], Set[str]]] = {}
        self.stale: Set[str] = set()

    def _followed(self, dn: str):
        """The dimension's state if it can be followed from here without the document."""
        if dn in self.dims:
            return self.dims[dn]
        if self.base_ok and dn in self.base and dn not in self.stale:
            self.dims[dn] = (self.base[dn], {}, {}, set())
            return self.dims[dn]
        return None

    def is_leaf(self, at: int, dimension: str, element: str) -> bool:
        dn = normalise(dimension)
        state = self._followed(dn)
        if state is None:  # built from the document as the operations before this one leave it
            if self.doc is None:
                self.doc = copy.deepcopy(self.document) if self.document is not None else {}
            apply_all(self.doc, list(self.ops[self.upto:at]))
            self.upto = at
            spec = next((d for d in self.doc.get("dimensions", []) if normalise(d["name"]) == dn), None)
            state = self.dims[dn] = (outline_dimension(spec) if spec is not None else None, {}, {}, set())
            self.stale.discard(dn)
        source, added, removed, created = state
        name = normalise(element)
        e = source.id_of(element) if source is not None else None
        if e is None and name not in created:
            return False
        if added.get(name):
            return False  # an earlier operation put a child under it
        gone = removed.get(name, set())
        return e is None or all(normalise(source.elements[c].name) in gone for c, _ in source.elements[e].children)  # type: ignore[union-attr]

    def step(self, op: dict) -> None:
        kind = op.get("op")
        dim = op.get("dimension")
        dn = normalise(dim) if isinstance(dim, str) else None
        if kind in ("add_elements", "move_element") and dn is not None:
            state = self._followed(dn)
            if state is None:
                return  # built from the document when next asked, this operation included
            _, added, removed, created = state

            def child(parent: Optional[str], name: str, on: bool) -> None:
                c = normalise(name)
                created.add(c)
                if parent is not None:
                    p = normalise(parent)
                    (added if on else removed).setdefault(p, set()).add(c)
                    (removed if on else added).get(p, set()).discard(c)

            if kind == "add_elements":
                stack: List[Tuple[int, str]] = [(-1, op["under"])] if op.get("under") is not None else []
                for line in op.get("elements") or []:
                    depth, name = outline_depth(str(line)), outline_name(str(line))
                    while stack and stack[-1][0] >= depth:
                        stack.pop()
                    child(stack[-1][1] if stack else None, name, True)
                    stack.append((depth, name))
            else:
                frm, to = op.get("from"), op.get("to")
                if frm is not None and (to is None or normalise(frm) != normalise(to)):
                    child(frm, op["element"], False)
                if to is not None:
                    child(to, op["element"], True)
        elif kind in _OUTLINE_RESETS:
            if kind == "rename" or dn is None:
                self.base_ok = False
                self.stale |= set(self.dims)
                self.dims.clear()
            else:
                self.dims.pop(dn, None)
                self.stale.add(dn)


@dataclass
class _Sandbox:
    id: str
    name: str
    parent: str  # "base" or a sandbox id
    base_version: int
    engine: IncrementalEngine
    writes: Dict[CellKey, _Write] = field(default_factory=dict)
    ops: Dict[str, dict] = field(default_factory=dict)  # op_id -> result, for safe retries
    validated: Optional[int] = None  # number of writes when last validated clean
    # Spread patterns this sandbox can repeat: the base's, plus those of its own spreads.
    patterns: Dict[CellKey, dict] = field(default_factory=dict)
    spread_here: set = field(default_factory=set)  # totals spread in this sandbox
    # Structure (8a): the sandbox's subsets per dimension (the base's when it branched, plus its
    # own changes) and its structure operations, in order.
    subsets: Dict[str, Dict[str, Subset]] = field(default_factory=dict)
    structure: List[dict] = field(default_factory=list)
    # 8a.3: a sandbox whose operations change the compiled model (rules, labels, subsets a rule
    # targets) has its own model, compiled from the base document with its operations, and an
    # engine built from its inputs under that model. None: the base's model.
    model: Optional[Model] = None
    # Dec 8: how many cells removes with keep sum made when it was last built (as in Rust: a write
    # over one later does not change it)
    summed: int = 0
    # Dec 8 (the overwrite warning): what a refresh found this sandbox's values replace (other
    # commits' cells, definitions, cleared inputs), one line each; its commit needs keep_mine.
    contested: List[str] = field(default_factory=list)


def _contested_cells(n: int, version: int, sandbox: str) -> str:
    who = f" (sandbox {sandbox})" if sandbox else ""
    return f"{n} cell{'' if n == 1 else 's'} changed by version {version}{who}"


BROUGHT_NOTE = ("Number cells a removed dimension held, brought back with it at their values then. They are in the sandbox "
                "(read_cells shows them) but not listed in changes; commit_sandbox loads them into the base in one go. "
                "Text cells brought back are listed in changes.")


def _brought(sb: "_Sandbox") -> int:
    """Dec 8: the numbers a revert or restore brought back past a remove (_Write.brought)."""
    return sum(1 for w in sb.writes.values() if w.brought)


SUMMED_NOTE = ("Cells a remove with keep sum made: each the total over the removed dimension's leaves, by weight, as its total "
               "summed them. They are in the sandbox (read_cells shows them) but not listed in changes; commit_sandbox loads them "
               "into the base in one go, and sets the cells they were summed from aside (a revert or restore brings those back).")


def _summed(sb: "_Sandbox") -> int:
    """Dec 8: the cells removes with keep sum made, as the sandbox was last built."""
    return sb.summed


def _own_writes(sb: "_Sandbox") -> int:
    """A sandbox's writes, without the numbers it brought back or summed (the Rust server keeps those in its engine)."""
    return len(sb.writes) - _brought(sb) - sum(1 for w in sb.writes.values() if w.summed)


def sum_over(cube: Cube, p: int, weights: Mapping[int, object], cells: Mapping[Coord, object], rounding: bool
             ) -> Tuple[Dict[Coord, Decimal], int, int, List[str], List[str], List[str]]:
    """Dec 8 (restructure_cube remove keep sum): `cells` of `cube` summed over position p, each
    leaf by its weight under the total (`weights`, leaf id to weight). Returns the sums keyed by
    the coordinate without p, the cells summed, the cells on leaves outside the total (dropped),
    and the cells that cannot be summed: text, float, and sums with more decimals than the cell's
    type holds (rounded half away from zero when `rounding`)."""
    from fractions import Fraction
    totals: Dict[Coord, object] = {}
    texts: List[str] = []
    floats: List[str] = []
    summed = outside = 0
    for coord in sorted(cells):
        value = cells[coord]
        label = lambda: f"{cube.name}: {', '.join(cube.names(coord).values())}"  # noqa: E731
        if isinstance(value, str):
            texts.append(f"{label()} = {value!r}")
            continue
        w = weights.get(coord[p])
        if w is None:
            outside += 1
            continue
        if cube.cell_type(coord).kind == "float":
            floats.append(f"{label()} = {value}")
            continue
        summed += 1
        rest = coord[:p] + coord[p + 1:]
        totals[rest] = totals.get(rest, 0) + Fraction(value) * w
    out: Dict[Coord, Decimal] = {}
    decimals: List[str] = []
    for rest, total in totals.items():
        coord = rest[:p] + (next(iter(weights)),) + rest[p:]
        t = cube.cell_type(coord)
        scaled = Fraction(total) * 10 ** t.scale
        if scaled.denominator == 1:
            if scaled != 0:  # a zero is an empty cell (as a written 0 is)
                out[rest] = Decimal(scaled.numerator).scaleb(-t.scale)
            continue
        if not rounding:
            shown = Decimal(round(Fraction(total) * 10 ** (t.scale + 4))).scaleb(-(t.scale + 4))  # exact, half-even (as in Rust)
            decimals.append(f"{cube.name}: {', '.join(n for i, n in enumerate(cube.names(coord).values()) if i != p)} = "
                            f"{shown:f}... ({t})")
            continue
        units = (abs(scaled) + Fraction(1, 2)).__floor__()  # half away from zero, exactly
        if units != 0:
            out[rest] = Decimal(units if scaled > 0 else -units).scaleb(-t.scale)
    return out, summed, outside, texts, floats, decimals


def _compact(entries: List[dict]) -> Optional[dict]:
    """Shorter cell lists (8a.5c): with two or more entries, the dimensions every entry's cell has
    at the same element move to one 'fixed' map, and each cell keeps only the others. None (the
    list unchanged) for fewer than two entries or when no dimension is shared."""
    if len(entries) < 2:
        return None
    first = entries[0]["cell"]
    fixed = {d: e for d, e in first.items() if all(x["cell"].get(d) == e for x in entries[1:])}
    if not fixed:
        return None
    for x in entries:
        x["cell"] = {d: e for d, e in x["cell"].items() if d not in fixed}
    return fixed


def _closed_notes(cube, ids_by_pos: Mapping[int, Sequence[int]], base) -> List[str]:
    """Dec 8 (the second agent trial: a half-year read with a part month in it looked 22% short):
    for each dimension with a closed_through, a note when the elements a read covers reach both
    the closed leaves (those up to the mark, by element id) and later ones."""
    notes = []
    for p, d in enumerate(cube.dims):
        mark = d.closed_mark()
        if mark is None or not sees(d, d.closed_through):
            continue
        ids = ids_by_pos.get(p, [base[p]] if base is not None else [])
        later, earlier = set(), False
        for e in ids:
            for leaf in d.leaf_set_under(e):
                if leaf > mark:
                    later.add(leaf)
                else:
                    earlier = True
        if earlier and later:
            first = [x for x in sorted(later) if sees(d, x)]  # security step 1c: only names the caller can read
            names = ", ".join(d.elements[x].name for x in first[:3]) + (", ..." if len(first) > 3 else "")
            notes.append(f"{d.name} is closed through {d.elements[d.closed_through].name}: this read also covers later elements"
                         + (f" ({names})" if first else "") + ", whose data may be partial or missing.")
    return notes


def _with_fixed(result: dict, key: str) -> dict:
    """result with result[key] compacted and, when that shortens it, 'fixed' placed just before key."""
    fixed = _compact(result[key])
    if fixed is None:
        return result
    out = {}
    for k, v in result.items():
        if k == key:
            out["fixed"] = fixed
        out[k] = v
    return out


COMMIT_CONFLICTS_SHOWN = 5  # a refused commit names at most this many conflicts
REFRESH_CONFLICTS_SHOWN = 20  # refresh_sandbox names at most this many conflicting cells; it counts them all


def _met_label(entry: dict) -> str:
    """A conflict or cleared input from refresh_sandbox, in a line: cube and cell, or the subset or rule."""
    if "cell" in entry:
        return f"{entry['cube']} " + ", ".join(f"{d}={e}" for d, e in entry["cell"].items()) + (f" ({entry['deleted']})" if "deleted" in entry else "")
    return ", ".join(f"{k} {v}" for k, v in entry.items() if k not in ("base_now", "sandbox_keeps"))


SPREAD_SHARED = ("value", "method", "mode", "shape_from")


def _spreads_same(result: dict) -> dict:
    """write_cells with two or more spreads (8a.5c): what every spread shares (the value, method,
    mode and shape_from the call gave, and the cell's shared dimensions as 'cell') goes once in
    'spreads_same', before the list; each spread keeps the rest."""
    spreads = result["spreads"]
    if len(spreads) < 2:
        return result
    same = {f: spreads[0][f] for f in SPREAD_SHARED if f in spreads[0] and all(f in e and e[f] == spreads[0][f] for e in spreads[1:])}
    fixed = _compact(spreads)
    if fixed:
        same["cell"] = fixed
    for e in spreads:
        for f in same:
            if f != "cell":
                del e[f]
    out = {}
    for k, v in result.items():
        if k == "spreads":
            out["spreads_same"] = same
        out[k] = v
    return out


def _op_key(op_id) -> str:
    """write.rs op_key: the key an op_id's answer is kept under, the caller's own (security review)."""
    p = PRINCIPAL.get()
    return f"{p.lower()}\x1f{op_id}" if p is not None else op_id


_PRIVATE_SAVE: ContextVar[bool] = ContextVar("private_save", default=False)  # step 5d: _save_private's own key
UNREAD_SUGGESTION = "Your roles do not give read on it. Ask a model admin to change the grants."
RULE_HIDDEN = "Calculated by a rule that reads cells, or names elements, attributes or cubes, you cannot read; its text is not shown."
TRACE_HIDDEN = "The trace passes through cells you cannot read, so it is not shown."


def _rule_hidden(cube, rule) -> bool:
    """Whether a rule's text names an element the caller cannot see (a reference to one, or a
    target that covers one), an attribute hidden from it, or reads a cube it may not read (step
    5c). Always False for a caller no grant limits."""
    if VIEWER.get() is None:
        return False
    if any(not sees(r.cube.dims[p], e) for r in rule.refs if r.cube is not None for p, e in r.overrides.items()):
        return True
    if any(r.cube is not None and r.cube is not cube and not reads_cube(r.cube) for r in rule.refs):
        return True
    if any(r.attr_of is not None and hides_attribute(*r.attr_of) for r in rule.refs):
        return True
    return any(not sees(cube.dims[p], e) for p, ids in rule.target_sets.items() for e in ids)


def subset_hidden(model, dim, s) -> bool:
    """Whether a subset's definition reads something the caller may not read (step 5c): an
    element it cannot see, a hidden attribute, a cube it may not read, or for a data stage or a
    sort by value any cell it reads. Such a subset is not there for the caller: its members
    would tell what it cannot read ("Salary over 100,000")."""
    if VIEWER.get() is None or s.standard:
        return False
    if s.hierarchy is not None and any(e is not None and not sees(dim, e) for e in (s.hierarchy[1], s.hierarchy[6])):
        return True
    if s.picklist is not None and any(not sees(dim, e) for e in s.picklist[0]):
        return True
    attrs = list(dim.attribute_defs)
    named = ([s.text[1]] if s.text is not None and s.text[1] is not None else []) + [t[0] for t in (s.where or [])] \
        + ([s.sort[2]] if s.sort is not None and s.sort[2] is not None else [])
    if any(hides_attribute(dim.name, attrs[a]) for a in named):
        return True
    cells = ([s.data[:2]] if s.data is not None else []) + ([s.sort[3]] if s.sort is not None and s.sort[3] is not None else [])
    return any(_cells_hidden(model, dim, name, coord) for name, coord in cells)


def _cells_hidden(model, dim, cube_name: str, coord) -> bool:
    """Whether the caller may not read some cell a data stage reads: the cube at `coord`, the
    subset's dimension open (-1), at each of its live elements."""
    c = next((x for n, x in model.cubes.items() if normalise(n) == normalise(cube_name)), None)
    if c is None or hides_cube(c) or not reads_cube(c):
        return True
    if any(e >= 0 and not sees(c.dims[p], e) for p, e in enumerate(coord)):
        return True
    levels = cube_levels(c.dims, c.name)
    if levels is None:
        return False
    pos, at = list(coord).index(-1), list(coord)
    for e in dim.live():
        at[pos] = e.id
        if cell_level(levels, at) < 1:
            return True
    return False


RIGHT_NAMES = ("none", "read", "write")


def _rights_rule_text(model, r) -> Tuple[str, str]:
    """A rights rule as a refusal names it: whose and on which cube, and ": its text" unless the
    text names an element the caller cannot see (step 3)."""
    cube = model.cubes[r.cube]
    who = f"role '{r.role}' on cube '{cube.name}'" + (f" ({_slice_text(r.slice_names)})" if r.slice_names else "")
    return who, ("" if _rule_hidden(cube, r.rule) else f": {r.text}")


def _slice_text(sl: Mapping) -> str:
    """A rights rule's slice in a message: "Version: Actual, Entity: AU01"."""
    return ", ".join(f"{k}: {v}" for k, v in sl.items())


def _coord_hidden(cube, coord) -> bool:
    """Whether a cell holds an element the caller cannot see, or is one it may not read."""
    if any(not sees(d, e) for d, e in zip(cube.dims, coord)):
        return True
    levels = cube_levels(cube.dims, cube.name)
    return levels is not None and cell_level(levels, coord) == 0


def _private_hidden(op) -> bool:
    """rights.rs private_hidden: whether a structure change is to another principal's private
    subset (security review): counted, never shown."""
    from .subsets import PRIVATE_PREFIX
    me, subset = PRINCIPAL.get(), op.get("subset") if isinstance(op, dict) else None
    if me is None or not isinstance(subset, str):
        return False
    key = normalise(subset)
    return key.startswith(normalise(PRIVATE_PREFIX)) and not key.startswith(normalise(private_key(me, "")))


def _label_hidden(model, label) -> bool:
    """Whether a structure change, or its label, names an element of a dimension the caller is
    limited in and cannot see."""
    d = model.dimensions.get(label.get("dimension")) if isinstance(label, dict) and isinstance(label.get("dimension"), str) else None
    if d is None or not limited(d):
        return False

    def names(v):
        if isinstance(v, str):
            yield v
        elif isinstance(v, (list, tuple)):
            for x in v:
                yield from names(x)
        elif isinstance(v, dict):
            for x in v.values():
                yield from names(x)
    return any(d.has(n) and not sees(d, d.resolve(n).id) for k, v in label.items() if k not in ("dimension", "op") for n in names(v))


def _names_hidden(hidden, obj) -> bool:
    """Whether any {"cube", "cell"} object inside obj names a cell hidden(cube, cell) says is hidden."""
    if isinstance(obj, dict):
        if "cell" in obj and isinstance(obj.get("cell"), dict) and hidden(obj.get("cube"), obj["cell"]):
            return True
        return any(_names_hidden(hidden, v) for v in obj.values())
    if isinstance(obj, list):
        return any(_names_hidden(hidden, v) for v in obj)
    return False


class _NoAccess:
    """A cell the caller may not read (security step 2): it shows as {"access": "none"}."""


NO_ACCESS = _NoAccess()


def _out(value) -> object:
    if value is NO_ACCESS:
        return {"access": "none"}
    return str(value) if isinstance(value, Decimal) else value


def _number(value) -> bool:
    """A numeric cell value (Decimal or float), as opposed to text, empty or no access."""
    return value is not None and value is not NO_ACCESS and not isinstance(value, str)


def _size(value) -> object:
    """Sort key by magnitude: numbers by absolute value, text and empty as 0."""
    return abs(value) if _number(value) else 0


def _touches(x: dict, kind: str, dim: Optional[str], name: str) -> Tuple[bool, Optional[str], str]:
    """Whether committed operation `x` changes an object (kind, dimension, name), and the
    object's dimension and name after it (renames are followed). A rename of the object, or of
    something inside a dimension, changes it; a rename of the dimension holding it does not."""
    def same(a: object, b: object) -> bool:
        return a is not None and b is not None and normalise(str(a)) == normalise(str(b))
    op, t = x["op"], x.get("target") or {}
    if op == "rename":
        if x["kind"] == kind and same(x["from"], name) and (kind in ("cube", "dimension") or same(x.get("dimension"), dim)):
            return True, dim, x["to"]
        if kind in ("element", "attribute") and x["kind"] == "dimension" and same(x["from"], dim):
            return False, x["to"], name
        return kind == "dimension" and x["kind"] in ("element", "attribute") and same(x.get("dimension"), name), dim, name
    if op == "relink":
        return False, dim, name
    if kind == "cube":
        return same(x.get("cube"), name) or same(t.get("cube"), name), dim, name
    if kind == "dimension":
        return same(x.get("dimension"), name) or same(t.get("dimension"), name), dim, name
    if not (same(x.get("dimension"), dim) or same(t.get("dimension"), dim)):
        return False, dim, name
    if kind == "attribute":
        return same(x.get("attribute"), name) or same(t.get("attribute"), name), dim, name
    named = [x.get("element"), t.get("element"), x.get("under"), x.get("move_to")]
    if op == "move_element":
        named += [x.get("from"), x.get("to")]
    if op == "add_elements":
        named += added_names(x)
    return any(same(n, name) for n in named), dim, name


def _added_objects(h: dict) -> List[Tuple[str, Optional[str], str]]:
    """What an addition operation made: (kind, dimension, name), in order."""
    if h["op"] == "add_cube":
        return [("cube", None, h["cube"])]
    if h["op"] == "add_dimension":
        return [("dimension", None, h["dimension"])]
    if h["op"] == "add_attribute":
        return [("attribute", h["dimension"], h["attribute"])]
    return [("element", h["dimension"], n) for n in added_names(h)]


def _dimensions_made(history: Sequence[dict]) -> Set[str]:
    """The names (normalised) dimensions made in `history` had at any point in it."""
    made: Set[str] = set()
    for h in history:
        if h["op"] == "add_dimension":
            made.add(normalise(h["dimension"]))
        elif h["op"] == "rename" and h["kind"] == "dimension" and normalise(h["from"]) in made:
            made.add(normalise(h["to"]))
    return made


def _nodes(node) -> Iterable[object]:
    """Every node of a rule expression, references' lookups included."""
    import dataclasses
    yield node
    if dataclasses.is_dataclass(node):
        for f in dataclasses.fields(node):
            if f.name in ("cube",):
                continue
            v = getattr(node, f.name)
            for x in (v if isinstance(v, list) else v.values() if isinstance(v, dict) and f.name == "lookups" else [v]):
                if dataclasses.is_dataclass(x) and not isinstance(x, type):
                    yield from _nodes(x)


def _subset_problem(spec: object, cube: str, dim, keep: str) -> Optional[str]:
    """Why a subset definition (a stage at any depth reading cells of `cube`) stops having its
    meaning once `dim` leaves the cube keeping `keep`: a cell naming `dim` (it could not name it
    after), or one leaving it out where a read without it looks at another element than `keep`
    (the default or top total: it would read the kept cells alone after). None: it keeps it."""
    from .model import default_name
    if isinstance(spec, Mapping):
        if isinstance(spec.get("cube"), str) and normalise(spec["cube"]) == normalise(cube):
            cell = spec.get("cell") if isinstance(spec.get("cell"), Mapping) else {}
            named = next((v for k, v in cell.items() if normalise(str(k)) == normalise(dim.name)), None)
            if named is not None:
                return f"names '{dim.name}' in the cell it filters on (leave it out: once removed, the cube holds '{keep}' alone)"
            read = default_name(dim)
            if read is not None and normalise(read) != normalise(keep):
                return f"filters on cells of '{cube}' at '{read}' of '{dim.name}', which hold more than '{keep}'"
        for v in spec.values():
            why = _subset_problem(v, cube, dim, keep)
            if why is not None:
                return why
    if isinstance(spec, list):
        for v in spec:
            why = _subset_problem(v, cube, dim, keep)
            if why is not None:
                return why
    return None


def _remove_problem(cube: Cube, rule, targets: List[Cube], p: int, keep: int, dim) -> Optional[str]:
    """Why a rule stops having a meaning once dimension `dim` (position p) leaves targets[0],
    keeping element `keep`; None: it keeps it (items naming `keep` are taken out of its text)."""
    from .rules import Elem, Lookup, Parent, Leaves, Ref
    own = cube is targets[0]
    if own:
        ts = rule.target_sets.get(p)
        if ts is not None and set(ts) != {keep}:
            return f"calculates elements of '{dim.name}' other than the kept one"
    for n in list(_nodes(rule.expr)) + ([rule.target] if own else []):
        if own and isinstance(n, (Elem, Parent, Lookup)) and n.pos == p:
            return f"uses the cell's element of '{dim.name}'" if isinstance(n, Elem) else f"looks along '{dim.name}'"
        if own and isinstance(n, Leaves) and n.pos == p:
            return f"reads the last leaf along '{dim.name}'"
        if not isinstance(n, Ref):
            continue
        if own and n.attr_of is not None and normalise(n.attr_of[0]) == normalise(dim.name):
            return f"reads attributes of '{dim.name}' for each cell"
        if not any(n.cube is t for t in targets):
            continue
        if p in n.lookups:
            return f"looks up an element of '{dim.name}'"
        if p in n.overrides and n.overrides[p] != keep:
            return f"reads elements of '{dim.name}' other than the kept one"
        if not own and any(pos == p for pos, _ in n.shared):
            return f"reads '{targets[0].name}' at the cell's own element of '{dim.name}'"
    return None


class _Move:
    """Element and cube ids from one model to another, by name (8a.4). Compiling with the base's
    ledger keeps every committed id, but names a sandbox added get ids in document order, so a
    later change, an undo or a refresh can give them other ids. Cells move by name; a cell whose
    element or cube is gone has nowhere to go (None)."""

    def __init__(self, old: Model, new: Model) -> None:
        self.same = old is new
        self.old, self.new = old, new
        self.names = Translate(old, new)  # 8b.1: renamed names follow their rename
        self._dims: Dict[str, Optional[List[Optional[int]]]] = {}  # None: the same ids
        self._shapes: Dict[str, object] = {}  # cube -> _shape

    def _dim(self, name: str) -> Optional[List[Optional[int]]]:
        if name not in self._dims:
            od = self.old.dimensions[name]
            nd = next((d for n, d in self.new.dimensions.items() if normalise(n) == normalise(self.names.dimension(name))), None)
            if nd is None:
                ids: Optional[List[Optional[int]]] = [None] * len(od.elements)
            else:
                ids = [nd.id_of(self.names.element(name, e.name)) for e in od.elements]
                if all(i == e.id for i, e in zip(ids, od.elements)):
                    ids = None
            self._dims[name] = ids
        return self._dims[name]

    def cube(self, name: str) -> Optional[str]:
        return name if self.same else next((n for n in self.new.cubes if normalise(n) == normalise(self.names.cube(name))), None)

    def _shape(self, cname: str):
        """How a cube's coordinates map when its dimensions changed (restructure_cube add, Dec 6):
        None when they did not; else, per position of the new cube, ("old", position) or ("at",
        element id) for a dimension added to it (its added_at), and the old positions whose
        dimension is gone with the element a cell must hold there to move (its added_at). False
        when cells have nowhere to go (a dimension added or gone without added_at)."""
        if cname not in self._shapes:
            oc, nc = self.old.cube(cname), self.new.cubes[self.cube(cname)]  # type: ignore[index]
            new_names = [normalise(d.name) for d in nc.dims]
            old_names = [normalise(self.names.dimension(d.name)) for d in oc.dims]
            if new_names == old_names:
                self._shapes[cname] = None
            else:
                def kept(cube, dim, name):  # Dec 7: where a cube without dim kept its cells (removed_at)
                    el = cube.removed_at.get(name)
                    eid = dim.id_of(el) if el is not None else None
                    return eid if eid is not None and not dim.elements[eid].children else None

                plan: list = []
                for q, n in enumerate(new_names):
                    if n in old_names:
                        plan.append(("old", old_names.index(n)))
                    elif q in nc.added_at:
                        plan.append(("at", nc.added_at[q]))
                    elif kept(oc, nc.dims[q], n) is not None:
                        plan.append(("at", kept(oc, nc.dims[q], n)))
                    else:
                        plan = None  # type: ignore[assignment]
                        break
                gone = [(p, oc.added_at[p] if p in oc.added_at else kept(nc, oc.dims[p], n))
                        for p, n in enumerate(old_names) if n not in new_names]
                ok = plan is not None and all(e is not None for _, e in gone)
                self._shapes[cname] = (plan, gone) if ok else False
        return self._shapes[cname]

    def coord(self, cname: str, coord: Coord) -> Optional[Coord]:
        if self.same:
            return coord
        if self.cube(cname) is None:
            return None
        dims = self.old.cube(cname).dims
        shape = self._shape(cname)
        if shape is False:
            return None
        if shape is not None:
            plan, gone = shape
            if any(coord[p] != e for p, e in gone):
                return None
            moved = self.coord_in(dims, coord, {p for p, _ in gone})
            if moved is None:
                return None
            return tuple(x if kind == "at" else moved[x] for kind, x in plan)
        return self.coord_in(dims, coord)

    def coord_in(self, dims, coord: Coord, dropped=frozenset()) -> Optional[Coord]:
        out = []
        for p, (d, e) in enumerate(zip(dims, coord)):
            if p in dropped:
                # A position the move drops keeps no element: its dimension may not be on the
                # other side at all (Dec 6: a dimension made and added in one sandbox, its cells
                # mapped to the base for diff_sandbox and the commit, mapped nowhere).
                out.append(e)
                continue
            ids = self._dim(d.name)
            n = e if ids is None else ids[e]
            if n is None:
                return None
            out.append(n)
        return tuple(out)

    def key(self, key: CellKey) -> Optional[CellKey]:
        to = self.coord(key[0], key[1])
        return None if to is None else (self.cube(key[0]), to)  # type: ignore[return-value]

    def keys(self, mapping: Mapping[CellKey, object]) -> Tuple[dict, List[CellKey]]:
        """A map keyed by cells, moved; and the keys that have nowhere to go."""
        if self.same:
            return dict(mapping), []
        out, dropped = {}, []
        for k, v in mapping.items():
            to = self.key(k)
            if to is None:
                dropped.append(k)
            else:
                out[to] = v
        return out, dropped

    def cells(self, cells: Mapping[str, Mapping[Coord, object]]) -> Dict[str, Dict[Coord, object]]:
        if self.same:
            return {n: dict(v) for n, v in cells.items()}
        out: Dict[str, Dict[Coord, object]] = {}
        for cname, values in cells.items():
            to = self.cube(cname)
            if to is None:
                continue
            moved = out.setdefault(to, {})
            for coord, v in values.items():
                c = self.coord(cname, coord)
                if c is not None:
                    moved[c] = v
        return out

    def pattern(self, cname: str, p: dict) -> Optional[dict]:
        if self.same:
            return p
        shares = {}
        for coord, v in p["shares"].items():
            to = self.coord(cname, coord)
            if to is None:
                return None
            shares[to] = v
        return {**p, "shares": shares}


def _rights_levels(cube, depends: List[int], sizes: List[int], level) -> bytearray:
    """Security step 4d: a rights rule's level at every combination of the elements of the
    positions it varies over (mixed radix, the last position fastest). The rule is worked out at
    leaves only (deleted ones left out); a total takes the lowest level of its children of
    non-zero weight, worked up from the leaves one position at a time."""
    dims = [cube.dims[p] for p in depends]
    stride = _strides(sizes)
    leaves = _leaf_lists(dims)
    levels = bytearray([2]) * math.prod(sizes)
    coord = [0] * len(cube.dims)
    for combo in itertools.product(*leaves):
        for p, e in zip(depends, combo):
            coord[p] = e
        levels[sum(e * s for e, s in zip(combo, stride))] = level(coord)
    _totals_pass(dims, sizes, stride, leaves, levels)
    return levels


LOG_CHANGES = 64  # changes kept per cube
LOG_CELLS = 10_000  # cells listed per change, past which it is "too many"


def _strides(sizes: List[int]) -> List[int]:
    stride = [1] * len(sizes)
    for j in range(len(sizes) - 2, -1, -1):
        stride[j] = stride[j + 1] * sizes[j + 1]
    return stride


def _leaf_lists(dims) -> List[List[int]]:
    return [[e.id for e in d.elements if not e.children and not e.deleted] for d in dims]


def _totals_pass(dims, sizes: List[int], stride: List[int], leaves: List[List[int]], levels: bytearray) -> None:
    """Each total's level: the lowest of its children of non-zero weight, one position at a time
    (leaves at the positions after it, anything at those before)."""
    _totals_pass_in(dims, stride, leaves, [range(s) for s in sizes], levels)


def _totals_pass_in(dims, stride: List[int], leaves, elements, levels: bytearray) -> None:
    """_totals_pass over some elements only: per position, `leaves` (leaves) and `elements` (the
    totals worked out, and anything their combinations take at the positions before)."""
    n = len(dims)
    for j, d in enumerate(dims):
        wanted = set(elements[j])
        order, seen = [], set()  # the totals, children before their parents
        for start in range(len(d.elements)):
            stack = [(start, False)]
            while stack:
                e, done = stack.pop()
                if done:
                    if d.elements[e].children and e in wanted:
                        order.append(e)
                    continue
                if e in seen:
                    continue
                seen.add(e)
                stack.append((e, True))
                stack.extend((c, False) for c, _ in d.elements[e].children)
        pos = [i for i in range(n) if i != j]
        others = [elements[i] if i < j else leaves[i] for i in pos]
        for combo in itertools.product(*others):
            base = sum(e * stride[i] for e, i in zip(combo, pos))
            for e in order:
                m = 2
                for c, w in d.elements[e].children:
                    if w != 0 and not d.elements[c].deleted:
                        m = min(m, levels[base + c * stride[j]])
                levels[base + e * stride[j]] = m


class Api:
    def __init__(self, model: Model, data: Mapping[str, Mapping[Coord, Decimal]]) -> None:
        self.model = model
        self.base = IncrementalEngine(model, data)
        self.version = 0
        # Milestone 10: who the call running now acts for (the server sets it), and each commit's
        # principal by version, for explain_cell's history (as the commit record holds it in Rust).
        self.author: Optional[str] = None
        self.authors: Dict[int, Optional[str]] = {}
        self.history: Dict[CellKey, List[dict]] = {}  # committed changes per input cell
        # Dec 7 (restructure_cube remove): the input cells a commit dropped with a dimension it took
        # out of a cube, and their histories, by the commit's version and the cube's name, cells by
        # their elements' names; a revert or restore past that commit writes them back.
        self.set_aside: Dict[int, Dict[str, dict]] = {}
        self.reverts: Dict[int, int] = {}  # Dec 5: version -> the version it undid (create_sandbox revert_version)
        self.restores: Dict[int, int] = {}  # Dec 5: version -> the version it restored (create_sandbox restore_version)
        # Per total: the exact shares it was last spread with (committed), for spread='last_pattern'.
        self.patterns: Dict[CellKey, dict] = {}
        self.sandboxes: Dict[str, _Sandbox] = {}
        # Sandboxes open when a link fill changed the base (mcp_server.fill_links): their base moved
        # with no new version, so their next refresh replays even when their base version is current.
        self.filled_since: set = set()
        self._next = 1
        self._shared: Optional[dict] = None  # deepcopy memo: model objects, shared by every engine copy
        self._loading = False  # load_dimension writes attribute values in larger steps
        self._direct_ops: Dict[str, dict] = {}  # op_id -> result, for write_cells without a sandbox and load_data
        self.import_dir: Optional[Path] = None  # load_data's files (NIISA_IMPORT_DIR overrides it)
        # Structure (8a): the committed subsets per dimension, and each committed structure
        # operation with its version, for revert.
        self.subsets: Dict[str, Dict[str, Subset]] = {d.name: dict(d.subsets) for d in model.dimensions.values()}
        self.structure_history: List[dict] = []
        # The model document (8a.3): what the model was compiled from, with every committed
        # structure operation applied. Sandboxes compile their own from it.
        self.document: Optional[dict] = copy.deepcopy(getattr(model, "source", None))
        for c in model.cubes.values():  # aliases resolve from the committed attribute values
            if c.kind == "attribute":
                c.dims[0].set_aliases(self.base.leaf[c.name])

    def __getstate__(self) -> dict:
        # The deepcopy memo is keyed by object ids, which mean nothing after unpickling; rebuild it on demand.
        return {**self.__dict__, "_shared": None}

    def __setstate__(self, state: dict) -> None:
        self.__dict__.update(state)
        self.__dict__.setdefault("reverts", {})
        self.__dict__.setdefault("restores", {})
        self.__dict__.setdefault("filled_since", set())
        if "subsets" not in state:  # saved before structure changes (8a)
            self.subsets = {d.name: dict(getattr(d, "subsets", {})) for d in self.model.dimensions.values()}
            self.structure_history = []
            for sb in self.sandboxes.values():
                sb.subsets, sb.structure = self._copy_subsets(), []
        if "document" not in state:  # saved before rule changes (8a.3)
            self.document = copy.deepcopy(getattr(self.model, "source", None))
            for sb in self.sandboxes.values():
                sb.model = None

    # ----- helpers ------------------------------------------------------------------------
    @staticmethod
    def _default(dim: Dimension) -> Optional[str]:
        from .grants import sees  # security step 1c: a default the caller cannot see is no default
        name = default_name(dim)
        return name if name is None or sees(dim, dim.resolve(name).id) else None

    def _coord(self, cube: Cube, cell: Mapping[str, str]) -> Coord:
        if not isinstance(cell, Mapping):
            raise ApiError(f"A cell must be an object of dimension to element, not {cell!r}.",
                           [d.name for d in cube.dims], 'Give a cell like {"Entity": "Group", "Time": "Jan"}.')
        given = {cube.dim_index(d): str(name) for d, name in cell.items()}
        ids = []
        for i, dim in enumerate(cube.dims):
            name = given.get(i) or self._default(dim)
            if name is None:
                raise ApiError(f"No element given for dimension '{dim.name}', which has no single top element.",
                               [e.name for e in dim.live() if sees(dim, e.id)],
                               f'Add "{dim.name}": "<element>" to the cell.')
            ids.append(resolve_seen(dim, name).id)
        return tuple(ids)

    def _model(self, sandbox: Optional[str] = None) -> Model:
        """The model the base (None) or a sandbox sees."""
        sb = self.sandboxes.get(sandbox) if sandbox else None  # an unknown sandbox is reported where it was before
        return (sb.model or self.model) if sb is not None else self.model

    def _cube(self, name: str, sandbox: Optional[str] = None) -> Cube:
        model = self._model(sandbox)
        try:
            cube = model.cube(name)
        except ModelError:
            if VIEWER.get() is None:
                raise
            cube = None
        # internal (4b.2c): its inputs are read and written through cube.of; 8b: deleted; step 5a: hidden
        if cube is None or cube.kind == "input" or cube.deleted or hides_cube(cube):
            raise ModelError(f"There is no cube '{name}'.", _seen_cube_names(model), "Use one of the model's cubes.")
        return cube

    def _sandbox(self, sandbox_id: str) -> _Sandbox:
        if sandbox_id not in self.sandboxes:
            raise ApiError(f"There is no open sandbox '{sandbox_id}'.",
                           list(self.sandboxes) or ["(no open sandboxes)"],
                           "Use create_sandbox to start one, or one of the open sandboxes listed.")
        return self.sandboxes[sandbox_id]

    SANDBOX_ARGS = ("sandbox", "from_sandbox", "against")

    def resolve_sandbox_names(self, args: Mapping) -> dict:
        """A tool call's sandbox arguments may name a sandbox by the name given to create_sandbox
        instead of its id (F8). Ids win; a name must belong to exactly one open sandbox. The MCP
        server resolves names before the call, so every answer shows ids."""
        out = dict(args)
        for key in self.SANDBOX_ARGS:
            given = out.get(key)
            if not isinstance(given, str) or not given or given in self.sandboxes:
                continue
            hits = [sid for sid, sb in self.sandboxes.items() if normalise(sb.name) == normalise(given)]
            if len(hits) == 1:
                out[key] = hits[0]
            elif hits:
                raise ApiError(f"{len(hits)} open sandboxes are named '{given}'.", hits,
                               "Use the sandbox's id (create_sandbox returns it); a name works as a handle only when one open sandbox has it.")
        return out

    def _engine(self, sandbox: Optional[str]) -> IncrementalEngine:
        return self.base if not sandbox else self._sandbox(sandbox).engine

    # ----- structure (8a.1: saved subsets) -------------------------------------------------
    def _subsets(self, sandbox: Optional[str]) -> Dict[str, Dict[str, Subset]]:
        """Each dimension's subsets as the base or a sandbox sees them."""
        return self.subsets if not sandbox else self._sandbox(sandbox).subsets

    def _seen_subsets(self, sandbox: Optional[str]) -> Dict[str, Dict[str, Subset]]:
        """_subsets as the caller sees them: less those whose definitions read what it may not read
        (step 5c), and less other principals' private subsets, its own under the names it gave
        them, before a shared subset of that name (step 5d)."""
        pools = self._subsets(sandbox)
        principal = PRINCIPAL.get()
        if VIEWER.get() is None and principal is None:
            return pools
        model = self._model(sandbox)
        out: Dict[str, Dict[str, Subset]] = {}
        for d, pool in pools.items():
            view: Dict[str, Subset] = {}
            mine: Dict[str, Subset] = {}
            for k, s in pool.items():
                if principal is not None and s.scope == "private" and s.owner is not None:
                    if normalise(s.owner) == normalise(principal):
                        mine[subset_label(s)] = s
                    continue
                if d in model.dimensions and subset_hidden(model, model.dimensions[d], s):
                    continue
                view[k] = s
            taken = {normalise(m) for m in mine}
            out[d] = {**{k: s for k, s in view.items() if normalise(k) not in taken}, **mine}
        return out

    def _copy_subsets(self, model: Optional[Model] = None) -> Dict[str, Dict[str, Subset]]:
        """The base's subset pools, and those of dimensions `model` adds (as it compiled them)."""
        pools = {d: dict(pool) for d, pool in self.subsets.items()}
        for d in (model.dimensions.values() if model is not None else ()):
            pools.setdefault(d.name, dict(d.subsets))
        return pools

    @staticmethod
    def _rule_subsets(model: Model) -> set:
        """(dimension, normalised subset) pairs that a model's rule targets name."""
        return {(d, normalise(s)) for c in model.cubes.values() for d, s in getattr(c, "_rule_subsets", set())}

    def _needs_model(self, ops: Sequence[dict]) -> bool:
        """Whether operations change the compiled model: rules, labels, or a subset a rule targets."""
        targeted = self._rule_subsets(self.model)
        return any(changes_model(op) or (op["dimension"], normalise(op["subset"])) in targeted for op in ops)

    def _no_document(self) -> StructureError:
        return StructureError("This model was loaded without its model document, so its structure cannot change.", None,
                              "Serve the model from its model directory (model.json).")

    def _compile(self, ops: Sequence[dict]) -> Model:
        """The model the base document with `ops` compiles to, with the base's ledger, so every
        committed id stays. Refused when it is not additive (8a.4)."""
        if self.document is None:
            raise self._no_document()
        renames = Renames(ops)  # 8b.1: a rename keeps its id, so the ledger takes the new name
        model = Model.from_dict(document_with(self.document, list(ops)), renames.ledger(ledger_of_model(self.model)))
        model.renames = renames_of(self.model).then(renames)
        grown = {(normalise(op["dimension"]), normalise(op["under"])) for op in self._grown(ops)}
        reshaped = {normalise(op["cube"]) for op in ops if op["op"] in ("add_cube_dimension", "remove_cube_dimension")}
        changes = structure_changes(self.model, model, renames, moved_elements(ops), retyped(ops), grown, reshaped)
        if changes:
            n = len(changes)
            raise StructureError(f"This changes {n} thing{'s' if n != 1 else ''} the committed data depends on; only additions are allowed for now.",
                                 changes, "Add new elements, totals, hierarchies, attributes, dimensions and cubes beside the existing ones. "
                                          "Moves, deletes, renames and type changes come with 8b.")
        for c in model.cubes.values():  # aliases resolve from the committed attribute values, as in the base
            if c.kind == "attribute" and c.name in self.base.leaf:
                c.dims[0].set_aliases(self.base.leaf[c.name])
        return model

    def _structured(self, model: Model, inputs: Mapping[str, Mapping[Coord, object]],
                    clear: Optional[List[CellKey]] = None) -> IncrementalEngine:
        """The rebuild path: an engine built from `inputs` under `model`. Refused when a rule
        would calculate a cell that holds an input, unless `clear` is given: then those inputs
        are left out and listed in it."""
        clashes: List[Tuple[Cube, Coord, str]] = []
        for c in model.cubes.values():
            if not c.rules:
                continue
            for coord in sorted(inputs.get(c.name, {})):
                rule = next((r for r in c.rules if r.matches(coord, True)), None)
                if rule is not None and rule.stet_ref is None:  # a rule that stets holds them (4b.2c)
                    clashes.append((c, coord, rule.name))
        inputs = {n: dict(v) for n, v in inputs.items()}

        def refuse_or_clear(found):
            if found and clear is None:
                n = len(found)
                raise StructureError(f"The rules would calculate {n} cell{'s' if n != 1 else ''} that hold inputs.",
                                     [f"{c.name}: {', '.join(c.names(k).values())} (rule '{r}')" for c, k, r in found[:10]],
                                     "Clear those cells in this sandbox first (write_cells with an empty value), "
                                     "or give the rule a target that leaves them alone.")
            for c, coord, _ in found:
                del inputs[c.name][coord]
                clear.append((c.name, coord))  # type: ignore[union-attr]

        refuse_or_clear(clashes)
        engine = IncrementalEngine(model, inputs)
        # A rule that stets holds the inputs only where it stets; where it calculates, the input
        # would be hidden under its value, so it clashes too, unless the rule reads it (input()).
        def hides(rule) -> bool:
            return rule.stet_ref is not None and not any(r.held and r.held_of is None for r in rule.refs)

        hidden = []
        for c in model.cubes.values():
            if not any(hides(r) for r in c.rules):
                continue
            for coord in sorted(inputs.get(c.name, {})):
                rule = next((r for r in c.rules if r.matches(coord, True)), None)
                if rule is not None and hides(rule) and not engine._stets(rule, c, coord):
                    hidden.append((c, coord, rule.name))
        if not hidden:
            return engine
        refuse_or_clear(hidden)
        return IncrementalEngine(model, inputs)

    @staticmethod
    def _inputs(engine: IncrementalEngine) -> Dict[str, Dict[Coord, object]]:
        return engine.input_cells()

    def _with_writes(self, writes: Mapping[CellKey, "_Write"], model: Optional[Model] = None) -> Dict[str, Dict[Coord, object]]:
        """The base's inputs with writes applied; under `model` (the writes' model) when given,
        the base's inputs moved to it first (8b.1: its names may be renamed)."""
        inputs = self._inputs(self.base)
        if model is not None:
            inputs = _Move(self.model, model).cells(inputs)
        for (cname, coord), w in writes.items():
            if w.value is None:
                inputs.setdefault(cname, {}).pop(coord, None)
            else:
                inputs.setdefault(cname, {})[coord] = w.value
        return inputs

    def _replay(self, sb: "_Sandbox", ops: Sequence[dict], writes: Mapping[CellKey, "_Write"], old: Model,
                clear: Optional[List[CellKey]] = None, engine: Optional[IncrementalEngine] = None,
                force_model: bool = False) -> Tuple[Dict[CellKey, "_Write"], List[CellKey], _Move]:
        """Give a sandbox the structure `ops` make over the current base: its subset pools, and
        its own model and engine when they change the model (or `force_model`). `writes` are
        keyed under model `old` and move to the new model by name. The engine holds the inputs of
        `engine` (the sandbox's as they are, under `old`), or the base's with the writes replayed.
        Returns the writes moved, the keys of those with nowhere to go, and the move.
        `clear`: see _structured."""
        sb.summed = 0  # set below when removes with keep sum make cells
        if self._needs_model(ops) or force_model:
            model: Optional[Model] = self._compile(ops)
            move = _Move(old, model)  # type: ignore[arg-type]
            deleting = any(w.op_id == DELETED for w in writes.values()) or any(op["op"] in ("delete_element", "delete_attribute") for op in ops)
            retyping = any(w.op_id == RETYPED for w in writes.values()) or any(retypes(op) for op in ops)
            growing = any(w.op_id == GROWN for w in writes.values()) or bool(self._grown(ops))
            summing = [op for op in ops if op["op"] == "remove_cube_dimension" and op.get("sum")]
            if deleting or retyping or growing or summing or any(w.summed for w in writes.values()):
                # 8b: a delete's clears (8b.2: a type change's roundings, a leaf's moves; Dec 8: a
                # remove's sums) are worked out again each time
                writes, engine = {k: w for k, w in writes.items() if w.op_id not in (DELETED, RETYPED, GROWN, SUMMED)}, None
            keeping = any(w.op_id == KEPT for w in writes.values())
            if keeping:
                engine = None  # G3: from the base and the writes, as the kept values may have nowhere to go
            moved, dropped = move.keys(writes)
            if keeping:  # G3: a total's kept values go where it is a total again (its move undone)
                # Dec 6 (G4): not those on a total a later operation grows: the grow moves them on
                grows = {(normalise(op["dimension"]), normalise(op["under"])) for op in self._grown(ops)}
                def regrown(k: CellKey) -> bool:
                    c = model.cubes[k[0]]  # type: ignore[union-attr]
                    return any(not d.elements[e].is_leaf and (normalise(d.name), normalise(d.elements[e].name)) in grows
                               for d, e in zip(c.dims, k[1]))
                for key in [k for k, w in moved.items() if w.op_id == KEPT and not model.cubes[k[0]].is_leaf_coord(k[1]) and not regrown(k)]:  # type: ignore[union-attr]
                    del moved[key]
            inputs = move.cells(self._inputs(engine)) if engine is not None else self._with_writes(moved, model)
            # a stale sandbox's own writes may stand on elements deleted since: no cell holds them (as in Rust)
            gone = any(d._deleted for d in model.dimensions.values())  # type: ignore[union-attr]
            if deleting or gone:
                for c in model.cubes.values():  # type: ignore[union-attr]
                    at = [p for p, d in enumerate(c.dims) if d._deleted]
                    for coord in sorted(k for k in inputs.get(c.name, {}) if any(c.dims[p].elements[k[p]].deleted for p in at)) if at else []:
                        del inputs[c.name][coord]
                        if not deleting:
                            continue  # a stale sandbox's own writes there stay until it refreshes (as in Rust); the engine leaves them out
                        if (c.name, coord) in self.base_keys(c.name, coord, move):
                            moved[(c.name, coord)] = _Write(None, DELETED)
                        else:
                            moved.pop((c.name, coord), None)
                    # a base input the sandbox had cleared already is the delete's to clear too (as in Rust)
                    for key in [k for k, w in moved.items() if deleting and k[0] == c.name and w.value is None and w.op_id != DELETED
                                and at and any(c.dims[p].elements[k[1][p]].deleted for p in at)]:
                        if key in self.base_keys(c.name, key[1], move):
                            moved[key] = _Write(None, DELETED)
                        else:
                            del moved[key]  # a clear of a cell the base holds nothing in: nothing to do (as in Rust)
            if growing:
                self._grow(model, ops, inputs, moved, move)  # type: ignore[arg-type]
            if retyping:
                self._retype(model, ops, inputs, moved, move)  # type: ignore[arg-type]
            sb.summed = self._sum_removed(model, summing, inputs, moved, move) if summing else 0  # type: ignore[arg-type]
            built = self._structured(model, inputs, clear)  # type: ignore[arg-type]
        elif engine is not None:  # no model change, in place: a sandbox keeps the model it has (an old base's, if the base moved on)
            model, built, move = sb.model, engine, _Move(old, old)
            moved, dropped = dict(writes), []
        else:
            model, move = None, _Move(old, self.model)
            moved, dropped = move.keys(writes)
            built = self._build(moved)
        sb.model, sb.engine = model, built
        sb.subsets = self._copy_subsets(model)
        doc = copy.deepcopy(self.document) if self.document is not None else None
        sb.structure = []
        clean = [{k: v for k, v in op.items() if k != "was"} for op in ops]
        replaced = apply_all(doc, clean) if doc is not None else [None] * len(clean)
        for op, was in zip(clean, replaced):
            op["was"] = self._apply_structure(sb.subsets, op, sb.model) if op["op"] in SUBSET_OPS else was
            sb.structure.append(op)
        return moved, dropped, move

    def _retype(self, model: Model, ops: Sequence[dict], inputs: Dict[str, Dict[Coord, object]],
                moved: Dict[CellKey, "_Write"], move: "_Move") -> None:
        """8b.2: inputs whose cell type set_metadata type changes changed. Refused where a value
        has more decimals than its new type, unless the change says round: then each is rounded
        (half away from zero). Every base input whose type changed is written under RETYPED (its
        value, or the rounded one), so the commit carries each at its new type."""
        rounding = any(op.get("round") for op in ops if retypes(op))
        clearing = any(op.get("clear") for op in ops if retypes(op))
        refused: List[str] = []
        not_numbers: List[str] = []
        for c in model.cubes.values():
            if c.kind != "model":
                continue
            was = self.model.cubes.get(c.name)
            for coord in sorted(inputs.get(c.name, {})):
                value = inputs[c.name][coord]
                t = c.cell_type(coord)
                inside = was is not None and all(x < len(d.elements) for x, d in zip(coord, was.dims))
                old_t = was.cell_type(coord) if inside else t
                if t.kind == "text" and isinstance(value, Decimal):  # a number becomes its text, as its old type shows it
                    text = str(value.quantize(Decimal(1).scaleb(-old_t.scale), rounding=ROUND_HALF_UP)) if old_t.kind == "fixed" else str(value)
                    inputs[c.name][coord] = text
                    moved[(c.name, coord)] = _Write(text, RETYPED)  # type: ignore[arg-type]
                    continue
                if t.kind != "text" and isinstance(value, str):  # text becomes the number it reads as
                    try:
                        number = Decimal(value.strip().replace(",", ""))
                        ok = number.is_finite()
                    except InvalidOperation:
                        ok = False
                    if not ok:
                        if clearing:
                            del inputs[c.name][coord]
                            moved[(c.name, coord)] = _Write(None, RETYPED)
                        else:
                            not_numbers.append(f"{c.name}: {', '.join(c.names(coord).values())} = {value!r} ({t})")
                        continue
                    value = number
                    inputs[c.name][coord] = value
                    moved[(c.name, coord)] = _Write(value, RETYPED)
                if not isinstance(value, Decimal):
                    continue
                exact = value.quantize(Decimal(1).scaleb(-t.scale), rounding=ROUND_HALF_UP) if t.kind == "fixed" else value
                if exact != value and not rounding:
                    refused.append(f"{c.name}: {', '.join(c.names(coord).values())} = {value} ({t})")
                    continue
                own = moved.get((c.name, coord))
                changed = was is not None and all(x < len(d.elements) for x, d in zip(coord, was.dims)) and str(was.cell_type(coord)) != str(t)
                if exact != value or (changed and (own is None or own.op_id == RETYPED)):
                    inputs[c.name][coord] = exact
                    moved[(c.name, coord)] = _Write(exact, RETYPED)
        if not_numbers:
            n = len(not_numbers)
            raise StructureError(f"{n} cell{'s' if n != 1 else ''} hold{'' if n != 1 else 's'} text that is not a number.", not_numbers[:10],
                                 "Pass clear: true to clear them, or write numbers there first.")
        if refused:
            n = len(refused)
            raise StructureError(f"{n} cell{'s' if n != 1 else ''} hold{'' if n != 1 else 's'} more decimals than the new type allows.", refused[:10],
                                 "Pass round: true to round them to the new type (half away from zero), or choose a type with more decimals.")

    def _sum_removed(self, model: Model, ops: Sequence[dict], inputs: Dict[str, Dict[Coord, object]],
                     moved: Dict[CellKey, "_Write"], move: "_Move") -> int:
        """Dec 8: the cells removes with keep sum make (written under SUMMED), from the base's cells
        of each cube and its companion, summed over the dimension by its weights in `model`. A
        cell the sandbox wrote since keeps its write. Refused, as the remove step was, when the
        base now holds cells that cannot be summed."""
        base = self._inputs(self.base)
        made = 0
        for op in ops:
            nc = next((c for n, c in model.cubes.items() if normalise(n) == normalise(op["cube"])), None)
            oc = next((c for n, c in self.model.cubes.items() if c.kind == "model" and nc is not None and move.cube(n) == nc.name), None)
            if nc is None or oc is None:
                continue  # a cube the sandbox made: no base cells
            dim = model.dimensions[next(n for n in model.dimensions if normalise(n) == normalise(op["dimension"]))]
            p = next(i for i, d in enumerate(oc.dims) if normalise(move.names.dimension(d.name)) == normalise(dim.name))
            ids = move._dim(oc.dims[p].name)
            back = {(e if ids is None else ids[e]): e for e in range(len(oc.dims[p].elements))}
            total = dim.id_of(op["keep"])
            weights = {back[leaf]: w for leaf, w in dim.leaves_under(total).items() if leaf in back}
            pairs = [(oc, nc)] + [(x, model.cubes[move.cube(x.name)]) for x in self.model.cubes.values()
                                  if x.kind == "input" and x.of is not None and normalise(x.of) == normalise(oc.name) and move.cube(x.name)]
            for t, nt in pairs:
                out, _, _, texts, floats, decimals = sum_over(t, p, weights, base.get(t.name) or {}, bool(op.get("round")))
                found = texts + floats + decimals
                if found:
                    n = len(found)
                    raise StructureError(f"{n} cell{'s' if n != 1 else ''} of cube '{t.name}' in the base cannot be summed over "
                                         f"'{dim.name}' as the remove in this sandbox does.", found[:10],
                                         "Discard this sandbox and remove again (keep a leaf, or round: true).")
                names = [normalise(move.names.dimension(d.name)) for i, d in enumerate(t.dims) if i != p]
                at = [names.index(normalise(d.name)) for d in nt.dims]
                rest_dims = [d for i, d in enumerate(t.dims) if i != p]
                for rest, value in out.items():
                    mapped = move.coord_in(rest_dims, rest)
                    if mapped is None:
                        continue
                    coord = tuple(mapped[i] for i in at)
                    if (nt.name, coord) in moved:
                        continue  # the sandbox's own write there
                    inputs.setdefault(nt.name, {})[coord] = value
                    moved[(nt.name, coord)] = _Write(value, SUMMED, summed=True)
                    made += 1
        return made

    def _grown(self, ops: Sequence[dict]) -> List[dict]:
        """add_elements operations under an element that is a leaf (8b.2), and move_element
        operations to one (Dec 5, G2), the latter with under set to their to. Dec 6 (G4): a leaf
        where the operation stands in the sandbox's sequence (_Outlines follows each dimension's
        children through the operations before it, at a constant cost for each)."""
        out = []
        outlines = _Outlines(self.model, self.document, ops)
        for i, op in enumerate(ops):
            kind = op.get("op")
            if kind == "move_element" and op.get("to") is not None:
                cand: Optional[dict] = {**op, "under": op["to"]}
            elif kind == "add_elements" and op.get("under") is not None:
                cand = op
            else:
                cand = None
            if cand is not None and outlines.is_leaf(i, cand["dimension"], cand["under"]):
                out.append(cand)
            outlines.step(op)
        return out

    def _grow(self, model: Model, ops: Sequence[dict], inputs: Dict[str, Dict[Coord, object]],
              moved: Dict[CellKey, "_Write"], move: "_Move") -> None:
        """8b.2: inputs on a leaf that add_elements makes a total. Refused, the cells listed,
        unless the operation moves them to one of its new children (move_to) or clears them
        (clear); each move or clear is written under GROWN, so the commit carries it.
        Dec 5 (G2, move_element's move_to names an element that may hold cells already): where
        the child holds a committed value the move is refused, the cells listed, never added or
        overwritten; where this sandbox wrote the child, that write came after the move (the call
        refuses move_to over earlier writes) and stays, and the leaf's input there is cleared."""
        refused: List[str] = []
        taken: List[str] = []
        taker = ""
        for op in self._grown(ops):
            dim = model.dimensions[next(n for n in model.dimensions if normalise(n) == normalise(op["dimension"]))]
            leaf = dim.id_of(op["under"])
            child = dim.id_of(op["move_to"]) if op.get("move_to") else None
            for c in model.cubes.values():
                at = [p for p, d in enumerate(c.dims) if d is dim]
                if c.kind != "model" or not at:
                    continue
                for coord in sorted(k for k in inputs.get(c.name, {}) if any(k[p] == leaf for p in at)):
                    if child is None and not op.get("clear"):
                        refused.append(f"{c.name}: {', '.join(c.names(coord).values())}")
                        continue
                    value = inputs[c.name].pop(coord)
                    # Dec 6: a value this sandbox wrote (or kept, G3) goes on as its write, under its
                    # op_id, so a later replay keeps it; GROWN ones are worked out again each time
                    prior = moved.get((c.name, coord))
                    origin = prior.op_id if prior is not None and prior.op_id != GROWN and prior.value is not None else GROWN
                    if (c.name, coord) in self.base_keys(c.name, coord, move):
                        moved[(c.name, coord)] = _Write(None, GROWN)
                    else:
                        moved.pop((c.name, coord), None)
                    if child is not None:
                        to = tuple(child if p in at and k == leaf else k for p, k in enumerate(coord))
                        mine = moved.get((c.name, to))
                        if mine is not None and mine.op_id != GROWN:
                            continue  # this sandbox's later write to the child stays
                        if to in inputs[c.name]:
                            taken.append(f"{c.name}: {', '.join(c.names(to).values())}")
                            taker = taker or op["move_to"]
                            continue
                        inputs[c.name][to] = value
                        moved[(c.name, to)] = _Write(value, origin)  # type: ignore[arg-type]
        if taken:
            n = len(taken)
            raise StructureError(f"'{taker}' already holds {n} value{'s' if n != 1 else ''} where the leaf's inputs would go; "
                                 "they are not added together or overwritten.", taken[:10],
                                 f"Clear those cells of '{taker}' first (commit that), or pass clear: true instead of move_to to clear the leaf's inputs.")
        if refused:
            n = len(refused)
            raise StructureError(f"The leaf becoming a total holds {n} input{'s' if n != 1 else ''}, and a total cannot hold input.", refused[:10],
                                 "Pass move_to (a new child under it, a leaf) to move them there, or clear: true to clear them.")

    @staticmethod
    def _new_type(model: Model, target: dict, key: str, value: str) -> Optional[str]:
        """8b.2: a type set_metadata gives, checked: an element's type changes to any type (values
        kept, rounded with round, text converted, or cleared with clear); a cube's default stays
        fixed; "" takes an element's type away."""
        if value == "" and key == "type":
            return None
        try:
            new = NumericType.parse(value)
        except Exception:
            raise ApiError(f"'{value}' is not a type.", ["fixed(2)", "fixed(4)", "fixed(8)", "float"],
                           "Name a type such as fixed(4) (four decimals) or float.") from None
        if key == "default_type":
            if new.kind != "fixed":
                raise ApiError(f"A cube's default type must be fixed, not {new}.", ["fixed(2)", "fixed(4)", "fixed(8)"],
                               "Give the cube a fixed default, and type ratio elements float individually.")
            return str(new)
        return str(new)

    def base_keys(self, cname: str, coord: Coord, move: "_Move") -> set:
        """{(cube, coord)} when the base holds an input there (under the new model's ids), else empty."""
        back = _Move(move.new, self.model)
        bc, bk = back.cube(cname), back.coord(cname, coord)
        return {(cname, coord)} if bc is not None and bk is not None and self.base.stored_input(bc, bk) is not None else set()

    def _dimension(self, name: object, sandbox: Optional[str] = None) -> Dimension:
        model = self._model(sandbox)
        for dname, dim in model.dimensions.items():
            if normalise(dname) == normalise(str(name)) and not dim.deleted and not hides_dimension(dname):
                return dim
        names = [n for n, d in model.dimensions.items() if not d.deleted and not hides_dimension(n)]
        raise ApiError(f"There is no dimension '{name}'.", closest(str(name), names) or names,
                       "Use one of the model's dimensions; describe_model lists them.")

    def _apply_structure(self, subsets: Dict[str, Dict[str, Subset]], op: dict, model: Optional[Model] = None) -> Optional[dict]:
        """Apply one subset operation to a subsets map; returns the definition it replaced."""
        model = model or self.model
        pool = subsets[op["dimension"]]
        key = next((k for k in pool if normalise(k) == normalise(op["subset"])), None)
        was = pool[key].spec if key is not None else None
        if op["op"] == "delete_subset":
            if key is not None:
                del pool[key]
            return was
        new = define_subset(model, model.dimensions[op["dimension"]], op["subset"], op["definition"])
        if key is None:
            pool[op["subset"]] = new
        else:  # replaced where it was, so listings keep their order
            subsets[op["dimension"]] = {(op["subset"] if k == key else k): (new if k == key else v) for k, v in pool.items()}
        return was

    def _context(self, cube: Optional[Cube], sandbox: Optional[str]) -> dict:
        ctx: dict = {"state": "base" if not sandbox else f"sandbox {sandbox}", "base_version": self.version}
        if cube is not None:
            ctx = {"cube": cube.name, **ctx}
        if sandbox:
            sb = self._sandbox(sandbox)
            ctx.update(branched_at_version=sb.base_version, sandbox_writes=_own_writes(sb))
            if sb.base_version != self.version:
                ctx["note"] = "The base has changed since this sandbox branched; refresh_sandbox to rebase."
        return ctx

    @staticmethod
    def _unit(cube: Cube, coord: Coord) -> Optional[str]:
        # display formats (docs/display-formats.md): a cell's unit comes through the cube's
        # type_dimensions, in their order, as its type and format do; units elsewhere are not used
        for pos in cube.type_dimensions:
            unit = cube.dims[pos].elements[coord[pos]].unit
            if unit:
                return unit
        return None

    def _cell_out(self, cube: Cube, coord: Coord, value, locale: Optional[str] = None) -> dict:
        out = {"cell": cube.names(coord), "value": _out(value), "type": str(cube.cell_type(coord))}
        unit = self._unit(cube, coord)
        if unit:
            out["unit"] = unit
        text = None if locale is None else self._display(cube, coord, value, locale)
        if text is not None:
            out["text"] = text
        return out

    @staticmethod
    def _display(cube: Cube, coord: Coord, value, locale: str) -> Optional[str]:
        """A cell's value as its format shows it in a locale (docs/display-formats.md, build step 2):
        a number through the cell's format (or its type's default), a date attribute's value in the
        locale's form; None for other text and for an empty cell."""
        if value is None or value is NO_ACCESS:
            return None
        if isinstance(value, str):
            if cube.kind == "attribute" and cube.attribute_kind(coord[1]) == "date":
                return display_date(value, locale)
            return None
        t = cube.cell_type(coord)
        return display(value, cube.cell_format(coord), None if t.kind == "float" else t.scale, locale)

    @staticmethod
    def _locale(formatted: object, locale: object) -> Optional[str]:
        """The locale a read shows values in (formatted: true), or None for raw values only."""
        if formatted is not None and not isinstance(formatted, bool):
            raise ApiError(f"formatted must be true or false, not {formatted!r}.", ["true", "false"],
                           "Pass formatted: true to get each value's display text too.")
        if locale is not None and not formatted:
            raise ApiError("locale goes with formatted: true.", ["formatted"],
                           "Pass formatted: true with locale, or leave locale out.")
        if not formatted:
            return None
        if locale is None:
            return DEFAULT_LOCALE
        if locale not in LOCALES:
            raise ApiError(f"Locale {locale!r} is not one niisa shows.", list(LOCALES),
                           "Use one of the locales listed, or leave locale out for en-US.")
        return locale  # type: ignore[return-value]

    def _base_inputs(self) -> Dict[str, Dict[Coord, Decimal]]:
        return self.base.input_cells()

    def _new_id(self) -> str:
        sid = f"sb{self._next}"
        self._next += 1
        return sid

    # ----- 1. describe_model --------------------------------------------------------------
    def describe_model(self, sandbox: Optional[str] = None, document: bool = False, cube: Optional[str] = None,
                       dimension: Optional[str] = None) -> dict:
        subsets = self._seen_subsets(sandbox)
        model = self._model(sandbox)
        if document and (cube or dimension):
            raise ApiError("describe_model gives the document, or one cube or dimension, not both.", ["document", "cube", "dimension"],
                           "Call it with document: true for the whole document, or with cube or dimension for that part.")
        if document:
            if VIEWER.get() is not None:  # security step 3: every element and grant
                raise ApiError("The whole model document is for model admins: it holds every element and grant.", None, "Call describe_model without document for the summary, or ask a model admin.")
            if self.document is None:
                raise self._no_document()
            if sandbox:
                self._sandbox(sandbox)
            doc = self._sandbox_document(self._sandbox(sandbox)) if sandbox else copy.deepcopy(self.document)
            # 8a.5c: the document alone; the summary would repeat it.
            return {"context": self._context(None, sandbox), "document": doc, "model": model.name,
                    "open_sandboxes": self._open_sandboxes(),
                    "note": "The model document only; describe_model without document gives the summary and conventions."}
        only_cube = self._cube(cube, sandbox) if cube else None
        only_dim = self._dimension(dimension, sandbox) if dimension else None
        limit = DIMENSION_OUTLINE_LIMIT if only_dim else OUTLINE_LIMIT
        dims = []
        for d in model.dimensions.values():
            if (only_dim and d is not only_dim) or (only_cube and d not in only_cube.dims) or d.deleted or hides_dimension(d.name):
                continue
            entry = d.summary()
            live = d.live()
            if limited(d):  # security step 1c: only what the caller can read, and counts of only that
                live = [e for e in live if sees(d, e.id)]
                entry["elements"] = len(live)
                entry["leaves"] = sum(1 for x in d.leaf_ids if sees(d, x))
                entry["hierarchies"] = {h: d.elements[r].name for h, r in d.hierarchies.items() if sees(d, r)}
                entry.pop("roots", None)
                roots = sum(1 for e in live if not e.is_leaf and not seen_parents(d, e.id))  # readable tops
                if roots > len(entry["hierarchies"]):
                    entry["roots"] = roots
                entry = {k: entry[k] for k in ("name", "description", "elements", "leaves", "hierarchies", "roots", "depth") if k in entry}
            entry["default"] = self._default(d)
            if d.display_alias and not hides_attribute(d.name, d.display_alias):
                entry["display_alias"] = d.display_alias
            if d.closed_through is not None and sees(d, d.closed_through):
                entry["closed_through"] = d.elements[d.closed_through].name
            tops = _tops(d)
            if not tops:
                entry["elements_list"] = [e.name for e in live[:limit]]
            elif len(live) <= limit:
                # The whole structure, so an agent needs no search_elements call to find names or weights.
                entry["outline"] = _seen_outlines(d, tops) if limited(d) else {h: _outline(d, root) for h, root in tops.items()}
                placed = {e for root in tops.values() for e in _descendants(d, root)}
                standalone = [e.name for e in live if e.id not in placed]
                if standalone:
                    entry["standalone"] = standalone
            if [n for n in d.live_attributes() if not hides_attribute(d.name, n)]:
                entry["attributes"] = [{"name": n, "kind": k, **({"type": str(t)} if k == "numeric" else {}),
                                        **({"description": d.attr_descriptions[n]} if n in d.attr_descriptions else {})}
                                       for n, (k, t) in d.attribute_defs.items() if normalise(n) not in d.attr_deleted and not hides_attribute(d.name, n)]
                entry["attribute_cube"] = attribute_cube_name(d.name)
            own = [s for s in subsets.get(d.name, d.subsets).values() if not s.standard]
            if own:
                entry["subsets"] = [{"name": subset_label(s) if PRINCIPAL.get() is not None else s.name, **({"description": s.description} if s.description else {}),
                                     **({"scope": s.scope} if s.scope != "shared" else {}),
                                     **({"owner": s.owner} if s.owner is not None else {}),
                                     **subset_kind(s)} for s in own]
            dims.append(entry)
        cubes = []
        for c in model.cubes.values():
            if (only_cube and c is not only_cube) or (only_dim and only_dim not in c.dims) or c.kind == "input" or c.deleted or hides_cube(c):
                continue
            typed = [
                {"element": e.name, "dimension": c.dims[p].name, "type": str(e.numeric_type), **({"unit": e.unit} if e.unit else {}),
                 **({"format": e.format} if e.format else {})}
                for p in c.type_dimensions for e in c.dims[p].elements
                if (e.numeric_type is not None or e.unit or e.format) and not e.deleted and sees(c.dims[p], e.id)
            ]
            # display formats: a dimension of the cube whose formats it does not use (not in its type_dimensions)
            unused = [d.name for p, d in enumerate(c.dims) if p not in c.type_dimensions
                      and any(e.format and not e.deleted for e in d.elements)]
            units_unused = [d.name for p, d in enumerate(c.dims) if p not in c.type_dimensions
                            and any(e.unit and not e.deleted for e in d.elements)]
            link = getattr(model, "links", {}).get(c.name) if c.kind == "link" else None
            cubes.append({"name": c.name, "kind": c.kind, **({"of": c.of} if c.of else {}),
                          # 4b.5: what the link reads, as declared
                          **({"link": {"pins": dict(link.pins), "map": {k: {"dimension": v.dimension, "attribute": v.attribute}
                                                                       for k, v in link.map.items()}}} if link else {}),
                          "description": c.description, "dimensions": [d.name for d in c.shown_dims()],
                          "rules": [r.text for r in c.rules if not _rule_hidden(c, r)],
                          **({"rules_you_cannot_read": n} if (n := sum(1 for r in c.rules if _rule_hidden(c, r))) else {}),
                          **({"rule_descriptions": descriptions} if (descriptions := {r.name: r.description for r in c.rules
                                                                                      if r.description and not _rule_hidden(c, r)}) else {}),
                          "typed_elements": typed[:30],
                          "default_type": str(c.default_type),
                          **({"default_format": c.default_format} if c.default_format else {}),
                          **({"formats_not_used": unused} if unused else {}),
                          **({"units_not_used": units_unused} if units_unused else {})})
        result = {
            "context": self._context(None, sandbox),
            "model": model.name,
            "description": model.description,
            "settings": dict(model.settings),
            **({"closed_through": closed} if (closed := {d.name: d.elements[d.closed_through].name for d in model.dimensions.values()
                                                         if d.closed_through is not None and not d.deleted
                                                         and not hides_dimension(d.name) and sees(d, d.closed_through)}) else {}),
            "dimensions": dims,
            "cubes": cubes,
            **({"rights": [{"role": r.role, "cube": r.cube, **({"slice": dict(r.slice_names)} if r.slice_names else {}), "rule": r.text,
                            **({"deciders": list(r.deciders)} if r.deciders else {}),
                            "varies_over": [model.cubes[r.cube].dims[p].name for p in r.depends]} for r in model.rights_rules]}
               if model.rights_rules and not cube and not dimension and VIEWER.get() is None else {}),
            "open_sandboxes": self._open_sandboxes(),
        }
        if cube or dimension:
            return result  # a part: the conventions were in the first, whole answer
        return {**result, "conventions": [
                "A cell is {dimension: element}; a dimension left out means its 'default' element.",
                "Outlines indent two spaces per level; '-' before a name means it is subtracted from its parent, "
                "'~' that it has weight 0, and '*w ' that it has weight w (such as '*1/12 Jan'). An element can sit under several parents.",
                "Fixed-point values are exact decimal strings; float values (ratios) are numbers; text values are strings; empty is null.",
                "A dimension's closed_through (such as Month: Nov-26) is the last element whose data is complete; later elements may be "
                "partial or empty, and a read that mixes the two says so in its notes.",
                "Inputs go to leaf cells that no rule calculates, or where a rule stets. Totals and rule results are calculated.",
                "Writes go to a sandbox, or straight to the base (one commit) when write_cells has no sandbox. "
                "A write to a total must name a spread method: " + ", ".join(SPREAD_METHODS)
                + "; a proportional spread can follow another slice with shape_from (a leaf for a leaf, or a total for a total of the same outline, such as one year for another), 'repeat' writes the "
                "value itself into every leaf (such as one price for many products), and 'last_pattern' repeats the "
                "shares a total was last spread with. mode 'set', 'add', or 'scale' (multiply what is there by the value, e.g. 0.97; totals keep their shape). "
                "A spread may fill at most settings.max_new_spread_cells cells that hold no input.",
                "commit_sandbox validates and commits. Roll back commit N with create_sandbox(revert_version=N).",
                "A read_slice axis can take a subset in place of parent: {\"dimension\": \"Entity\", \"subset\": \"#_Leaves\"}. "
                "Every dimension has the standard subsets #_All, #_Leaves, #_Totals, '#_<root> tree' for each root, '#_Level n' (0 = leaves) "
                "and #_Default; a dimension's 'subsets' lists the model's own.",
                "Names starting '#_' are generated by niisa. A dimension's attributes are cells of cube '#_<Dimension>' over the dimension "
                "and '#_<Dimension>_' (the attribute names), read and written like any cube; in rules, #_Entity![#_Entity_:Exclude FX].",
            ]}

    def _open_sandboxes(self) -> List[dict]:
        return [{"id": s.id, "name": s.name, "writes": _own_writes(s), **({"structure_changes": len(s.structure)} if s.structure else {})}
                for s in self.sandboxes.values()]

    # ----- 2. search_elements -------------------------------------------------------------
    def search_elements(self, query: str, dimension: Optional[str] = None, limit: int = 20, sandbox: Optional[str] = None) -> dict:
        limit = max(1, min(int(limit), 100))
        if sandbox:
            self._sandbox(sandbox)
        model, pools = self._model(sandbox), self._seen_subsets(sandbox)
        if dimension:
            key = " ".join(dimension.split()).lower()
            dims = [d for n, d in model.dimensions.items() if " ".join(n.split()).lower() == key and not d.deleted and not hides_dimension(n)]
            if not dims:
                live = [n for n, d in model.dimensions.items() if not d.deleted and not hides_dimension(n)]
                raise ApiError(f"There is no dimension '{dimension}'.", closest(dimension, live) or live,
                               "Use one of the dimensions listed, or leave dimension out to search all.")
        else:
            dims = [d for d in model.dimensions.values() if not d.deleted and not hides_dimension(d.name)]
        q = " ".join(str(query).split()).lower()
        exact, partial, fuzzy = [], [], []
        for d in dims:
            seen = [e for e in d.live() if sees(d, e.id)]  # security step 1c
            names = {e.id: [e.name] + e.aliases + [x for a, x in d.alias_values.get(e.id, {}).items() if not hides_attribute(d.name, a)] for e in seen}
            for e in seen:
                lowered = [n.lower() for n in names[e.id]]
                if q in lowered:
                    exact.append((d, e))
                elif any(q in n for n in lowered):
                    partial.append((d, e))
        if not exact and not partial:  # close matches only on a miss
            for d in dims:
                fuzzy += [(d, d.resolve(name)) for name in closest(q, seen_names(d), n=limit)]
        found = exact + partial + fuzzy
        matches = []
        for d, e in found[:limit]:
            m = {"dimension": d.name, "element": e.name, "leaf": e.is_leaf,
                 "match": "exact" if (d, e) in exact else "contains" if (d, e) in partial else "close"}
            if e.aliases:
                m["aliases"] = e.aliases
            if shown := {a: x for a, x in d.alias_values.get(e.id, {}).items() if not hides_attribute(d.name, a)}:
                m["alias_attributes"] = shown
            if e.parents:
                m["parents"] = [d.elements[p].name for p, _ in e.parents[:PARENTS_SHOWN]]
                if len(e.parents) > PARENTS_SHOWN:
                    m["parents_total"] = len(e.parents)
            if not e.is_leaf:
                m["hierarchy"] = e.hierarchy
                m["children"] = len(e.children)
            for k in ("description", "unit"):
                if getattr(e, k):
                    m[k] = getattr(e, k)
            if e.numeric_type is not None:
                m["type"] = str(e.numeric_type)
            matches.append(m)
        result = {"context": self._context(None, sandbox), "query": query, "matches": matches}
        label = (lambda x: subset_label(x)) if PRINCIPAL.get() is not None else (lambda x: x.name)  # noqa: E731 (step 5d)
        found_subsets = [(d, sub) for d in dims for sub in pools[d.name].values() if not sub.standard and " ".join(label(sub).split()).lower() == q] + \
            [(d, sub) for d in dims for sub in pools[d.name].values() if not sub.standard and q in label(sub).lower() and " ".join(label(sub).split()).lower() != q]
        if found_subsets:
            result["subsets"] = [{"dimension": d.name, "subset": label(sub), **({"description": sub.description} if sub.description else {})}
                                 for d, sub in found_subsets[:limit]]
        if len(found) > limit:
            result["truncated"] = f"{len(found)} matches, showing {limit}. Give a dimension or a longer query to narrow it."
        if not matches:
            result["suggestion"] = "No element matches. Try part of the name, or describe_model to see the dimensions."
        return result

    # ----- 3. read_slice ------------------------------------------------------------------
    def _weights(self, cube: Cube, axis: Mapping) -> Dict[int, int]:
        """Weights of an axis's children in their parent, when not 1 (for example -1 under EBITDA)."""
        dim = cube.dims[cube.dim_index(axis["dimension"])]
        parent_name = axis.get("parent") or self._default(dim)
        if parent_name is None or axis.get("leaves") or axis.get("subset") is not None:
            return {}
        return {child: w for child, w in resolve_seen(dim, parent_name).children if w != 1}

    def _members(self, cube: Cube, axis: Mapping, role: str, engine: Optional[IncrementalEngine] = None,
                 sandbox: Optional[str] = None) -> Tuple[int, List[int]]:
        pos, ids = self._axis_members(cube, axis, role, engine or self.base, self._seen_subsets(sandbox))
        if limited(cube.dims[pos]):  # security step 1c: hidden elements are left out of an axis, as if not there
            ids = [i for i in ids if sees(cube.dims[pos], i)]
        if axis.get("where"):
            ids = self._where(cube.dims[pos], ids, axis["where"], engine or self.base)
        return pos, ids

    def _where(self, dim: Dimension, ids: List[int], spec, engine: IncrementalEngine) -> List[int]:
        """The members whose attributes meet every condition (values as the engine read sees them)."""
        if isinstance(spec, Mapping) and any(hides_attribute(dim.name, a) for a in dim.live_attributes()):
            shown = [a for a in dim.live_attributes() if not hides_attribute(dim.name, a)]  # step 5a: a hidden attribute is not there
            for name in spec:
                if hides_attribute(dim.name, str(name)) or not any(normalise(a) == normalise(str(name)) for a in dim.live_attributes()):
                    raise ApiError(f"Dimension '{dim.name}' has no attribute '{name}'.", shown, "Use one of its attributes (listed).")
        tests = parse_where(dim, spec, ApiError)
        with localcontext(DECIMAL_CONTEXT):
            return where_filter(dim, tests, ids, engine.value)

    def _axis_members(self, cube: Cube, axis: Mapping, role: str, engine: IncrementalEngine,
                      subsets: Mapping[str, Mapping[str, Subset]]) -> Tuple[int, List[int]]:
        if not isinstance(axis, Mapping) or "dimension" not in axis:
            raise ApiError(f"The {role} must name a dimension.", [d.name for d in cube.dims],
                           f'Give {role} like {{"dimension": "Account", "parent": "EBITDA"}}.')
        pos = cube.dim_index(axis["dimension"])
        dim = cube.dims[pos]
        if axis.get("subset") is not None:
            for key in ("parent", "leaves"):
                if axis.get(key):
                    raise ApiError(f"The {role} give both 'subset' and '{key}'.", ["subset", key],
                                   f"Give a subset, or a parent (with leaves if you want them), not both; 'where' still applies after a subset.")
            subset = find_subset(dim, axis["subset"], ApiError, subsets[dim.name])
            with localcontext(DECIMAL_CONTEXT):
                return pos, members(dim, subset, engine.value)
        parent_name = axis.get("parent") or self._default(dim)
        if parent_name is None:
            return pos, [e.id for e in dim.live()]
        parent = resolve_seen(dim, parent_name)
        if axis.get("leaves"):
            return pos, sorted(dim.leaf_set_under(parent.id))
        if parent.is_leaf:
            raise ApiError(f"'{parent.name}' in '{dim.name}' is a leaf, so it has no children to list.",
                           [dim.elements[p].name for p, _ in parent.parents if sees(dim, p)],
                           "Use one of its parents (listed) as the parent, or read_cells for the leaf itself.")
        return pos, [c for c, _ in parent.children]

    def read_slice(self, cube: str, rows: Mapping, columns: Optional[Mapping] = None,
                   filter: Optional[Mapping[str, str]] = None, compare_with: Optional[Mapping[str, str]] = None,
                   top: Optional[int] = None, include_empty: bool = False, limit: int = 25,
                   sandbox: Optional[str] = None, formatted: Optional[bool] = None, locale: Optional[str] = None,
                   offset: int = 0) -> dict:
        c = self._cube(cube, sandbox)
        loc = self._locale(formatted, locale)
        engine = self._engine(sandbox)
        filter = dict(filter or {})
        row_pos, row_ids = self._members(c, rows, "rows", engine, sandbox)
        col_pos, col_ids = (None, [None])
        if columns:
            if compare_with:
                raise ApiError("compare_with cannot be combined with columns.", ["columns", "compare_with"],
                               "Drop columns to get value, comparison and variance per row.")
            col_pos, col_ids = self._members(c, columns, "columns", engine, sandbox)
            if col_pos == row_pos:
                raise ApiError("Rows and columns use the same dimension.", [d.name for d in c.dims],
                               "Put a different dimension on the columns.")
        for p in (row_pos, col_pos):
            if p is not None and any(c.dim_index(d) == p for d in filter):
                raise ApiError(f"Dimension '{c.dims[p].name}' is on an axis and also in filter.", [d.name for d in c.dims],
                               "Remove it from filter; use the axis 'parent' to choose where it starts.")
        pinned = dict(filter)  # the axis dimensions at their first member: a flat dimension has no default to fall back on
        for p, ids in ((row_pos, row_ids), (col_pos, col_ids)):
            if p is not None:
                pinned[c.dims[p].name] = c.dims[p].elements[ids[0] if ids else first_seen(c.dims[p])].name
        base = list(self._coord(c, pinned))
        other = None
        if compare_with:
            other = list(self._coord(c, {**pinned, **compare_with}))
        limit = max(1, min(int(limit), MAX_ROWS))
        offset = max(0, int(offset))
        col_ids = col_ids[:MAX_COLUMNS] if col_pos is not None else col_ids
        row_weights = self._weights(c, rows)
        out_rows = []
        levels = cube_levels(c.dims, c.name)  # security step 2: a cell the caller may not read is no access

        def value(coord):
            if levels is not None and cell_level(levels, coord) == 0:
                return NO_ACCESS
            return engine.value(c.name, coord)

        with localcontext(DECIMAL_CONTEXT):
            for r in row_ids:
                values, coords, lvs = [], [], []
                for col in col_ids:
                    coord = list(base)
                    coord[row_pos] = r
                    if col_pos is not None:
                        coord[col_pos] = col
                    coords.append(tuple(coord))
                    lv = 2 if levels is None else cell_level(levels, tuple(coord))  # once per cell
                    lvs.append(lv)
                    values.append(NO_ACCESS if lv == 0 else engine.value(c.name, tuple(coord)))
                at = coords[0] if coords else None  # the row's cell (no columns: none)
                show = (lambda v: None) if loc is None else (lambda v: None if at is None else self._display(c, at, v, loc))
                entry = {"row": c.dims[row_pos].elements[r].name}
                if r in row_weights:
                    entry["weight_in_parent"] = weight_text(row_weights[r])
                if other is not None:
                    o = list(other)
                    o[row_pos] = r
                    cmp = value(tuple(o))
                    entry.update(value=_out(values[0]), compare=_out(cmp))
                    a, b = values[0], cmp
                    if (isinstance(a, Decimal) or isinstance(b, Decimal)) and not isinstance(a, str) and not isinstance(b, str) \
                            and a is not NO_ACCESS and b is not NO_ACCESS:
                        entry["variance"] = _out((a or Decimal(0)) - (b or Decimal(0)))
                    if loc is not None:
                        # the comparison and the variance show in the row's cell's format
                        for key, v in (("text", a), ("compare_text", b)):
                            if show(v) is not None:
                                entry[key] = show(v)
                        if "variance" in entry:
                            entry["variance_text"] = show((a or Decimal(0)) - (b or Decimal(0)))
                    values = [values[0], cmp]
                elif col_pos is None:
                    entry["value"] = _out(values[0])
                    if show(values[0]) is not None:
                        entry["text"] = show(values[0])
                else:
                    entry["values"] = [_out(v) for v in values]
                    if loc is not None:
                        entry["texts"] = [self._display(c, k, v, loc) for k, v in zip(coords, values)]
                if levels is not None:  # security step 2: cells the caller may read but not write
                    ro = [col for col, lv in zip(col_ids, lvs) if lv == 1]
                    if ro:
                        entry["read_only"] = [c.dims[col_pos].elements[x].name for x in ro] if col_pos is not None else True
                if include_empty or any(v is not None for v in values):
                    entry["_key"] = max((_size(v) for v in values), default=0)
                    out_rows.append(entry)
        if top:
            out_rows.sort(key=lambda e: e["_key"], reverse=True)
            out_rows = out_rows[: max(1, int(top))]
        shown = out_rows[offset:offset + limit]
        for e in out_rows:
            e.pop("_key")
        fixed = {d.name: d.elements[e].name for i, (d, e) in enumerate(zip(c.dims, base)) if i not in (row_pos, col_pos)}
        result = {"context": self._context(c, sandbox), "rows_dimension": c.dims[row_pos].name, "fixed": fixed, "rows": shown}
        if col_pos is not None:
            result["columns_dimension"] = c.dims[col_pos].name
            result["columns"] = [c.dims[col_pos].elements[x].name for x in col_ids]
        if compare_with:
            rows_dim = c.dims[row_pos].name  # each row compares with itself, so the rows' parent is not part of the comparison
            result["compare_with"] = {k: v for k, v in c.names(tuple(other)).items() if k != rows_dim and fixed.get(k) != v}  # type: ignore[arg-type]
        notes = []
        if offset:
            notes.append(f"{len(out_rows)} rows, showing rows {offset + 1} to {offset + len(shown)}." if shown else
                         f"{len(out_rows)} rows: offset {offset} is past the last.")
        elif len(out_rows) > limit:
            notes.append(f"{len(out_rows)} rows, showing {limit}. Use top, a lower parent, or a higher limit (up to {MAX_ROWS}), "
                         "or offset for the next page.")
        if offset or len(out_rows) > limit:
            result["total_rows"] = len(out_rows)
        if offset + len(shown) < len(out_rows):
            result["next_offset"] = offset + len(shown)
        if columns and len(self._members(c, columns, "columns", engine, sandbox)[1]) > MAX_COLUMNS:
            notes.append(f"Columns cut to {MAX_COLUMNS}. Choose a lower parent for the columns.")
        skipped = len(row_ids) - len(out_rows) if not top else None
        if skipped:
            notes.append(f"{skipped} empty rows left out; set include_empty to show them.")
        if notes:
            result["truncated"] = " ".join(notes)
        closed = _closed_notes(c, {p: ids for p, ids in ((row_pos, row_ids), (col_pos, col_ids)) if p is not None}, base)
        if closed:
            result["notes"] = closed
        return result

    # ----- 4. read_cells ------------------------------------------------------------------
    def read_cells(self, cube: str, cells: Sequence[Mapping[str, str]], sandbox: Optional[str] = None,
                   formatted: Optional[bool] = None, locale: Optional[str] = None) -> dict:
        c = self._cube(cube, sandbox)
        loc = self._locale(formatted, locale)
        engine = self._engine(sandbox)
        if not cells or len(cells) > 500:
            raise ApiError(f"read_cells takes 1 to 500 cells, not {len(cells or [])}.", None,
                           "Use read_slice for larger areas.")
        out, coords = [], []
        levels = cube_levels(c.dims, c.name)
        for cell in cells:
            coord = self._coord(c, cell)
            coords.append(coord)
            level = 2 if levels is None else cell_level(levels, coord)  # security step 2
            entry = self._cell_out(c, coord, NO_ACCESS if level == 0 else engine.value(c.name, coord), loc)
            if level == 1:
                entry["access"] = "read"
            out.append(entry)
        result = _with_fixed({"context": self._context(c, sandbox), "cells": out}, "cells")
        closed = _closed_notes(c, {p: [k[p] for k in coords] for p in range(len(c.dims))}, None)
        if closed:
            result["notes"] = closed
        return result

    # ----- 5. create_sandbox --------------------------------------------------------------
    def create_sandbox(self, name: Optional[str] = None, from_sandbox: Optional[str] = None,
                       revert_version: Optional[int] = None, rename_to: Optional[Mapping] = None,
                       restore_version: Optional[int] = None) -> dict:
        if restore_version is not None:
            if from_sandbox or revert_version is not None or rename_to is not None:
                raise ApiError("Give restore_version alone: the sandbox holds the whole model as it was at that version.",
                               ["restore_version"], "Restore into a fresh sandbox, then write further changes into it.")
            return self._restore_sandbox(int(restore_version), name)
        if from_sandbox and revert_version is not None:
            raise ApiError("Give from_sandbox or revert_version, not both.", ["from_sandbox", "revert_version"],
                           "Revert into a fresh sandbox, then write further changes into it.")
        if rename_to is not None:
            if revert_version is None:
                raise ApiError("rename_to goes with revert_version.", ["revert_version"],
                               "Pass rename_to with revert_version, to restore a deleted object under a new name.")
            if not isinstance(rename_to, Mapping) or not all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in rename_to.items()):
                raise ApiError(f"rename_to must map names to new names, not {rename_to!r}.", ["rename_to"],
                               'Write rename_to like {"Orders": "Orders 2026"}: the deleted object\'s name, then the name it comes back under.')
        sid = self._new_id()
        skipped = []
        if from_sandbox:
            parent = self._sandbox(from_sandbox)
            # Dec 6: so the clash check of a refresh applies (a stale delete again listed a deleted name twice).
            self._structure_clashes(parent)
            # Built over the current base, so it is current even if the parent is not.
            sb = _Sandbox(sid, name or sid, parent.id, self.version, self.base, dict(parent.writes))
        elif revert_version is not None:
            undo, skipped = self._revert_writes(int(revert_version))
            v = int(revert_version)
            if v in self.reverts or v in self.restores:
                was = self.reverts.get(v)
                what = f"undid version {was}" if was is not None else f"restored version {self.restores[v]}"
                again = f"version {was}'s changes" if was is not None else f"the changes after version {self.restores[v]}"
                raise ApiError(f"Version {v} {what}; undoing it would make {again} again, "
                               "which an undo cannot do safely (what it deleted, added or changed since may clash).",
                               [f"restore_version {v - 1}"],
                               f"restore_version {v - 1} gives the model as it was just before version {v}"
                               + (f" (it also takes back what changed after version {v})." if v < self.version else "."))
            sb = _Sandbox(sid, name or f"revert v{revert_version}", f"revert of version {revert_version}", self.version, self.base, undo)
        else:
            sb = _Sandbox(sid, name or sid, "base", self.version, self.base)
        sb.patterns = dict(self.patterns)
        if from_sandbox:
            sb.patterns.update({k: parent.patterns[k] for k in parent.spread_here})
            sb.spread_here = set(parent.spread_here)
        structure_skipped: List[dict] = []
        kept: List[dict] = []
        ops = parent.structure if from_sandbox else (self._revert_structure(int(revert_version), structure_skipped, kept, rename_to or {})
                                                     if revert_version is not None else [])
        put_back = len(ops)
        deleted: List[dict] = []
        if revert_version is not None and any(h["version"] == int(revert_version) and h["op"] in ADD_OPS for h in self.structure_history):
            # Dec 5: what the version added is deleted by the delete tools, so their checks apply, in
            # a sandbox holding the structure alone; the revert's values then go onto the result
            # (a leaf the version made a total takes its value back once its child is deleted).
            probe = _Sandbox(sid, sb.name, sb.parent, self.version, self.base)
            probe.patterns = dict(self.patterns)
            self._replay(probe, ops, {}, self.model)
            self.sandboxes[sid] = probe
            try:
                deleted = self._undo_additions(sid, int(revert_version), kept)
            finally:
                del self.sandboxes[sid]
            ops = [{k: v for k, v in op.items() if k != "was"} for op in probe.structure]
        sb.writes, _, move = self._replay(sb, ops, sb.writes, self._model(parent.id) if from_sandbox else self.model)
        if revert_version is not None:  # Dec 7: what a remove dropped comes back with its dimension
            self._bring_back(sb, int(revert_version) - 1, int(revert_version), f"revert-v{revert_version}")
        dropped: List[Tuple[CellKey, Tuple[_Write, str]]] = []
        if from_sandbox and parent.base_version != self.version:
            # Dec 5: a copy of a sandbox opened before deletes the base committed since leaves out
            # its writes to the deleted objects, as a refresh of it would (none reaches a hidden cell).
            dropped = self._writes_to_deleted(sb.writes, sb.model or self.model, parent.base_version)
            if dropped:  # Dec 6: and its engine is built without them, or a commit carries them into the base (as in Rust)
                gone = {key for key, _ in dropped}
                again = _Sandbox(sid, sb.name, sb.parent, self.version, self.base)
                again.patterns, again.spread_here = sb.patterns, sb.spread_here
                kept = {k: w for k, w in parent.writes.items() if move.key(k) not in gone}
                again.writes, _, move = self._replay(again, ops, kept, self._model(parent.id))
                sb = again
            for key, _ in dropped:
                sb.writes.pop(key, None)
        self._move_spreads(sb, move, self.patterns)
        self.sandboxes[sid] = sb
        result = {"context": self._context(None, sid), "sandbox": sid, "name": sb.name, "branched_from": sb.parent,
                  "writes": _own_writes(sb), **({"brought_back": _brought(sb)} if _brought(sb) else {}),
                  **({"structure_changes": len(sb.structure)} if sb.structure else {})}
        if dropped:
            model = sb.model or self.model
            result["writes_dropped"] = [{"cube": n, "cell": model.cubes[n].names(k), "sandbox_had": _out(w.value), "deleted": why}
                                        for (n, k), (w, why) in dropped[:MAX_ROWS]]
            result["note"] = (f"{len(dropped)} write{'s' if len(dropped) != 1 else ''} of {from_sandbox} went to objects deleted since it "
                              "opened and are not copied (listed in writes_dropped).")
        if revert_version is not None:
            result["note"] = (f"Holds the values from before version {revert_version} for {len(sb.writes)} cells. "
                              "Review with diff_sandbox, then commit_sandbox to roll back.")
            if skipped:
                result["skipped"] = skipped[:20]
                result["note"] += f" {len(skipped)} cells changed again after that version and were left as they are."
            if put_back:
                what = "subset definitions" if all(op["op"] in SUBSET_OPS for op in sb.structure[:put_back]) else "definitions"
                result["note"] += f" Puts back {put_back} {what} changed by that version."
            if structure_skipped:
                result["structure_skipped"] = structure_skipped
                what = "subsets" if all("subset" in x for x in structure_skipped) else "definitions"
                result["note"] += f" {len(structure_skipped)} {what} changed again later and were left as they are."
            if deleted:
                result["structure_deleted"] = deleted
                result["note"] += (f" Deletes the {len(deleted)} addition{'s' if len(deleted) != 1 else ''} that version made "
                                   "(structure_deleted), as delete_cube, delete_element and the others do.")
            if kept:
                result["structure_kept"] = kept
                result["note"] += (f" Keeps {len(kept)} addition{'s' if len(kept) != 1 else ''} of that version that later versions "
                                   "changed or wrote to (structure_kept); their cells that version wrote are emptied.")
            later = self._later_values(sb, int(revert_version))
            if later:
                result["later_values_changed"] = later[:20]
                result["note"] += (f" Rounds, moves or clears {len(later)} value{'s' if len(later) != 1 else ''} written after that version "
                                   "(later_values_changed, with the version that wrote each): commit only if that is meant.")
        return result

    def _later_values(self, sb: _Sandbox, version: int) -> List[dict]:
        """Dec 5: base values written after `version` that an undo's structure changes round, move
        or clear (its #retyped, #grown and #deleted writes), so the answer names them, not only the diff."""
        out = []
        for key, w in sorted(sb.writes.items(), key=lambda kv: kv[0]):
            if w.op_id not in (RETYPED, GROWN, DELETED) or key[0] not in self.model.cubes:
                continue
            entries = self.history.get(key)
            last = entries[-1]["version"] if entries else None
            if last is None or last <= version:
                continue
            now = self.base.value(key[0], key[1])
            if now == w.value:
                continue
            out.append({"cube": key[0], "cell": self.model.cube(key[0]).names(key[1]), "now": _out(now),
                        "after_undo": _out(w.value), "written_in": last})
        return out

    def _restore_sandbox(self, version: int, name: Optional[str]) -> dict:
        """create_sandbox restore_version (Dec 5, docs/cube-restructure.md "going back to version
        N"): a sandbox holding the model as it was at `version`. Every structure change since is
        undone, last first, in a sandbox holding the structure alone: an addition is deleted by the
        delete tools (their checks apply), anything else by the operation that puts back what it
        replaced. Every cell changed since then takes its value at `version`. Committed, it is a
        new version; history keeps everything since, so a restore can itself be restored past."""
        if not 0 <= version < self.version:
            raise ApiError(f"There is no earlier version {version} to restore; the base is at version {self.version}.",
                           [str(v) for v in range(self.version)] or ["(nothing committed yet)"],
                           "Pick a version before the current one (activity lists them); 0 is the model as it was loaded.")
        sid = self._new_id()
        probe = _Sandbox(sid, name or f"restore v{version}", f"restore of version {version}", self.version, self.base)
        probe.patterns = dict(self.patterns)
        self.sandboxes[sid] = probe
        deleted: List[dict] = []
        undone = 0
        pending: List[dict] = []  # operations that bring in no name, put in with one rebuild

        def flush() -> None:
            if pending:
                try:
                    self._restructure(probe, None, [{k: v for k, v in o.items() if k != "was"} for o in probe.structure] + pending)
                except (StructureError, ApiError) as exc:
                    raise StructureError(f"Restoring version {version} takes back the changes made since, "
                                         f"but {exc.problem[0].lower()}{exc.problem[1:]}", exc.valid_options,
                                         "Change what clashes, then restore again.") from None
                pending.clear()

        since = [h for h in self.structure_history if h["version"] > version]
        new_dims = _dimensions_made(since)
        try:
            for h in reversed(since):
                if h["op"] in ADD_OPS:
                    flush()
                    for kind, dim, made in reversed(_added_objects(h)):
                        if dim is not None and normalise(dim) in new_dims:
                            continue  # goes with the dimension, made since too
                        what = f"{kind} '{made}'" + (f" of '{dim}'" if dim else "")
                        try:
                            if kind == "cube":
                                self.delete_cube(made, sandbox=sid)
                            elif kind == "dimension":
                                self.delete_dimension(made, sandbox=sid)
                            elif kind == "element":
                                self.delete_element(dim, made, sandbox=sid)
                            else:
                                self.delete_attribute(dim, made, sandbox=sid)
                        except StructureError as exc:
                            raise StructureError(f"Restoring version {version} deletes the {what} that version {h['version']} added, "
                                                 f"but {exc.problem[0].lower()}{exc.problem[1:]}", exc.valid_options,
                                                 "Change or delete what still uses it, then restore again.") from None
                        deleted.insert(0, {"cube": made} if kind == "cube" else {"dimension": made} if kind == "dimension"
                                       else {"dimension": dim, kind: made})
                    continue
                op = undo_of(h)
                if op is None:
                    continue
                undone += 1
                if not new_names(op):
                    pending.append(op)
                    continue
                flush()
                try:
                    self._restructure(probe, op)  # with the renames that move deleted objects out of its names
                except (StructureError, ApiError) as exc:
                    raise StructureError(f"Restoring version {version} takes back version {h['version']}'s {h['op']}, "
                                         f"but {exc.problem[0].lower()}{exc.problem[1:]}", exc.valid_options,
                                         "Change what clashes, then restore again.") from None
            flush()
        finally:
            del self.sandboxes[sid]
        values: Dict[CellKey, _Write] = {}
        for key, entries in self._history_in_order():
            first = next((e for e in entries if e["version"] > version), None)
            if first is not None and first["old"] != self.base.stored_input(key[0], key[1]):  # not one it already has
                values[key] = _Write(first["old"], f"restore-v{version}")
        sb = _Sandbox(sid, probe.name, probe.parent, self.version, self.base, values)
        sb.patterns = dict(self.patterns)
        ops = [{k: v for k, v in op.items() if k != "was"} for op in probe.structure]
        sb.writes, _, move = self._replay(sb, ops, sb.writes, self.model)
        brought = self._bring_back(sb, version, None, f"restore-v{version}")  # Dec 7: what removes since dropped
        self._move_spreads(sb, move, self.patterns)
        self.sandboxes[sid] = sb
        result = {"context": self._context(None, sid), "sandbox": sid, "name": sb.name, "branched_from": sb.parent,
                  "writes": _own_writes(sb), **({"brought_back": _brought(sb)} if _brought(sb) else {}),
                  **({"structure_changes": len(sb.structure)} if sb.structure else {})}
        note = (f"Holds the model as it was at version {version}: {undone} definition change{'s' if undone != 1 else ''} since then "
                f"taken back, {len(values) + brought} cell{'s' if len(values) + brought != 1 else ''} changed since then at their values then.")
        if deleted:
            result["structure_deleted"] = deleted
            note += (f" Deletes the {len(deleted)} addition{'s' if len(deleted) != 1 else ''} made since then (structure_deleted), "
                     "as delete_cube, delete_element and the others do.")
        result["note"] = note + (f" Review with diff_sandbox, then commit_sandbox: the model becomes as at version {version}, as a new "
                                 "version; history keeps everything since, so the restore can itself be restored past.")
        return result

    def _move_spreads(self, sb: _Sandbox, move: _Move, base: Mapping[CellKey, dict]) -> None:
        """A sandbox's patterns after its model changed: `base`'s, and its own spreads moved by name."""
        own = {k: sb.patterns[k] for k in sb.spread_here if k in sb.patterns}
        sb.patterns, sb.spread_here = dict(base), set()
        for k, p in own.items():
            to, moved = move.key(k), move.pattern(k[0], p)
            if to is not None and moved is not None:
                sb.patterns[to] = moved
                sb.spread_here.add(to)

    def _revert_structure(self, version: int, skipped: List[dict], kept: List[dict], rename_to: Optional[Mapping] = None) -> List[dict]:
        """Operations that put back what a commit changed (subsets, rules, labels), for things no
        later commit changed again. What it added is deleted after them (_undo_additions). A deleted object that a
        later commit moved out of its name (Dec 5, a retirement) comes back under its name if it is
        free, else under the name rename_to gives it, else the revert is refused."""
        later = {op_key(h) for h in self.structure_history if h["version"] > version}
        undo: List[dict] = []
        for h in reversed([h for h in self.structure_history if h["version"] == version and h["op"] not in ADD_OPS]):
            if op_key(h) in later:
                if op_label(h) not in skipped:
                    skipped.append(op_label(h))
                continue
            op = undo_of(h)
            if op is not None:
                undo += self._restored_names(op, version, rename_to or {})
        return undo

    def _undo_additions(self, sid: str, version: int, kept: List[dict]) -> List[dict]:
        """Dec 5 (docs/cube-restructure.md): an undo deletes what the commit added (cubes,
        dimensions, elements, attributes), last added first, through delete_cube and the others in
        the revert's sandbox, so their checks apply: a later rule, subset or link naming one
        refuses the undo. An addition a later commit changed or wrote to stays, listed in `kept`
        with the version (the user, Dec 5: as cells changed again are left), and so does a
        dimension made in that version holding or used by one that stays. What a dimension made in
        that version holds goes, or stays, with it.
        Returns what it deleted."""
        added = self._additions(version)
        made: Dict[str, List[int]] = {normalise(name): [again] if again is not None else [] for kind, _, name, again in added if kind == "dimension"}
        for kind, dim, name, again in added:
            if again is None:
                continue
            if kind in ("element", "attribute") and normalise(dim) in made:
                made[normalise(dim)].append(again)
            if kind == "cube" and name in self.model.cubes:  # a cube that stays keeps the dimensions it uses
                for d in self.model.cubes[name].dims:
                    made.get(normalise(d.name), []).append(again)
        deleted: List[dict] = []
        for kind, dim, name, again in reversed(added):
            if kind in ("element", "attribute") and normalise(dim) in made:
                continue  # goes, or stays, with the dimension that version made
            if kind == "dimension" and made[normalise(name)]:
                again = min(made[normalise(name)])
            label = {"cube": name} if kind == "cube" else {"dimension": name} if kind == "dimension" else {"dimension": dim, kind: name}
            if again is not None:
                kept.insert(0, {**label, "changed_again_in": again})
                continue
            try:
                if kind == "cube":
                    self.delete_cube(name, sandbox=sid)
                elif kind == "dimension":
                    self.delete_dimension(name, sandbox=sid)
                elif kind == "element":
                    self.delete_element(dim, name, sandbox=sid)
                else:
                    self.delete_attribute(dim, name, sandbox=sid)
            except StructureError as exc:
                what = f"{kind} '{name}'" + (f" of '{dim}'" if dim else "")
                raise StructureError(f"Undoing version {version} deletes the {what} it added, but {exc.problem[0].lower()}{exc.problem[1:]}",
                                     exc.valid_options, "Change or delete those first (save_rule, save_subset), then undo the version again.") from None
            deleted.insert(0, label)
        return deleted

    def _additions(self, version: int) -> List[Tuple[str, Optional[str], str, Optional[int]]]:
        """What commit `version` added, in order: (kind, dimension, name, changed_again_in), names
        as the undo leaves them (the version's own renames undone, later ones kept). changed_again_in is the first later version that changed it (renamed,
        moved, deleted, gave it a child, metadata, a subset or attribute of a dimension...) or
        wrote to its cells, else None."""
        out = []
        history = self.structure_history
        for i, h in enumerate(history):
            if h["version"] != version or h["op"] not in ADD_OPS:
                continue
            objects = ([("cube", None, h["cube"])] if h["op"] == "add_cube" else [("dimension", None, h["dimension"])] if h["op"] == "add_dimension"
                       else [("attribute", h["dimension"], h["attribute"])] if h["op"] == "add_attribute"
                       else [("element", h["dimension"], n) for n in added_names(h)])
            for kind, dim, name in objects:
                again = None
                at = (dim, name)  # its names once the undo ran: the version's own renames are undone, later ones stay
                for x in history[i + 1:]:
                    hit, dim, name = _touches(x, kind, dim, name)
                    if hit and x["version"] > version:
                        again = x["version"]
                        break
                    if x["version"] > version:
                        at = _touches(x, kind, *at)[1:]
                if again is None:
                    again = self._written_after(kind, at[0], at[1], version)
                out.append((kind, at[0], at[1], again))
        return out

    def _written_after(self, kind: str, dim: Optional[str], name: str, version: int) -> Optional[int]:
        """The first version after `version` that wrote a cell of an addition (its cells, its
        values as an attribute or an element's attribute values), else None."""
        model = self.model
        if kind == "cube":
            match = lambda c, k: c in (name, input_cube_name(name))  # noqa: E731
        elif kind == "dimension":
            match = lambda c, k: c == attribute_cube_name(name)  # noqa: E731
        elif kind == "attribute":
            acube = model.cubes.get(attribute_cube_name(dim))
            at = acube.dims[1].resolve(name).id if acube is not None and acube.dims[1].has(name) else None
            match = lambda c, k: c == attribute_cube_name(dim) and k[1] == at  # noqa: E731
        else:
            d = model.dimensions.get(dim)
            if d is None or not d.has(name):
                return None
            e = d.resolve(name).id
            at = {c.name: [p for p, x in enumerate(c.dims) if x is d] for c in model.cubes.values()}
            match = lambda c, k: any(k[p] == e for p in at.get(c, ()))  # noqa: E731
        found = [x["version"] for (c, k), entries in self.history.items() if match(c, k) for x in entries if x["version"] > version]
        return min(found) if found else None

    def _restored_names(self, op: dict, version: int, rename_to: Mapping) -> List[dict]:
        """A restore of a deleted object, after the renames that retired it since `version`, then
        the rename that gives its name back (or rename_to's); other operations as they are."""
        kinds = {"restore_cube": ("cube", "cube"), "restore_dimension": ("dimension", "dimension"),
                 "restore_attribute": ("attribute", "attribute"), "restore_element": ("element", "element")}
        if op["op"] not in kinds:
            return [op]
        kind, field = kinds[op["op"]]
        dname = op.get("dimension") if kind in ("element", "attribute") else None
        original = current = op[field]
        retired = False
        for h in self.structure_history:
            if (h["version"] > version and h["op"] == "rename" and h["kind"] == kind and normalise(h["from"]) == normalise(current)
                    and (dname is None or normalise(h.get("dimension") or "") == normalise(dname))):
                current, retired = h["to"], retired or bool(h.get("retired"))
        if not retired:
            return [op]
        want = next((v for k, v in rename_to.items() if normalise(k) == normalise(original)), original)
        want = " ".join(want.split())
        model = self.model
        if kind == "cube":
            holder = next((c.name for c in model.cubes.values() if not c.deleted and normalise(c.name) == normalise(want)), None)
        elif kind == "dimension":
            holder = next((d.name for d in model.dimensions.values() if not d.deleted and normalise(d.name) == normalise(want)), None)
        else:
            dim = model.dimensions[dname]
            names = dim.live_attributes() if kind == "attribute" else [e.name for e in dim.live()]
            holder = next((n for n in names if normalise(n) == normalise(want)), None)
        label = {"element": f"Element '{original}' of '{dname}'", "attribute": f"Attribute '{original}' of '{dname}'",
                 "dimension": f"Dimension '{original}'", "cube": f"Cube '{original}'"}[kind]
        if holder is not None:
            raise ApiError(f"{label} cannot come back under the name '{want}': the {kind} '{holder}' made since holds it.",
                           [f"rename_to {{\"{original}\": \"...\"}}"],
                           f"Rename that {kind} first, or pass rename_to with a new name for the restored one, "
                           f'like {{"{original}": "{original} restored"}}.')
        back = {"op": "rename", "kind": kind, **({"dimension": dname} if dname else {}), "from": current, "to": want}
        return [{**op, field: current}, back]

    def _bring_back(self, sb: "_Sandbox", since: int, only: Optional[int], op_id: str) -> int:
        """Dec 7: into a revert of version `only`, or a restore of version `since` (only None), the
        inputs set aside by removes after `since`, at their values then (the old value of the
        first change after it), where the sandbox's cube has their elements again and the
        sandbox has no write of its own there. Returns how many it wrote."""
        model = sb.model or self.model
        done = 0
        for v in sorted(self.set_aside):
            if v <= since or (only is not None and v != only):
                continue
            for cname, aside in self.set_aside[v].items():
                cube = next((c for n, c in model.cubes.items() if normalise(n) == normalise(cname) and c.kind != "input"), None)
                if cube is None or sorted(normalise(d) for d in aside["dimensions"]) != sorted(normalise(d.name) for d in cube.dims):
                    continue
                at = [next(i for i, n in enumerate(aside["dimensions"]) if normalise(n) == normalise(d.name)) for d in cube.dims]
                for names, entries in aside["history"].items():
                    first = next((e for e in entries if e["version"] > since), None)
                    if first is None or first["old"] is None:
                        continue
                    coord = tuple(d.id_of(names[i]) for d, i in zip(cube.dims, at))
                    if any(x is None for x in coord) or (cube.name, coord) in sb.writes:
                        continue
                    sb.engine.write(cube.name, coord, first["old"])  # type: ignore[union-attr]
                    sb.writes[(cube.name, coord)] = _Write(first["old"], op_id, brought=not isinstance(first["old"], str))
                    done += 1
        return done

    def _revert_writes(self, version: int) -> Tuple[Dict[CellKey, _Write], List[dict]]:
        """Writes that put back the values from before a commit, for cells no later commit changed."""
        if not 1 <= version <= self.version:
            raise ApiError(f"There is no committed version {version}; the base is at version {self.version}.",
                           [str(v) for v in range(1, self.version + 1)] or ["(nothing committed yet)"],
                           "Pick a version from commit_sandbox results or explain_cell history.")
        undo: Dict[CellKey, _Write] = {}
        skipped = []
        for key, entries in self._history_in_order():
            mine = [e for e in entries if e["version"] == version]
            if not mine:
                continue
            if entries[-1]["version"] != version:
                skipped.append({"cube": key[0], "cell": self.model.cube(key[0]).names(key[1]), "changed_again_in": entries[-1]["version"]})
                continue
            undo[key] = _Write(mine[0]["old"], f"revert-v{version}")
        return undo, skipped

    def _build(self, writes: Mapping[CellKey, _Write]) -> IncrementalEngine:
        """A copy of the base engine with the given writes replayed.

        Copying keeps the base's stored totals and rule cells (building an engine from inputs
        takes about 100 times longer). Objects of the model, including the rule references the
        engine keys on, are shared rather than copied."""
        if self._shared is None:
            self._shared = {}
            _collect(self.model, self._shared)
        engine = copy.deepcopy(self.base, dict(self._shared))
        for (cube, coord), w in writes.items():
            c = self.model.cubes.get(cube)
            if c is not None and any(d.elements[e].deleted for d, e in zip(c.dims, coord)):
                continue  # a stale write on an element deleted since: no cell holds it (refresh drops it, as in Rust)
            engine.write(cube, coord, w.value)
        if writes:
            _check_storable(engine)
        return engine

    # ----- 6. write_cells -----------------------------------------------------------------
    def write_cells(self, sandbox: Optional[str] = None, cube: str = "", cells: Sequence[Mapping] = (),
                    op_id: Optional[str] = None, spread: Optional[str] = None, mode: str = "set",
                    shape_from: Optional[Mapping[str, str]] = None) -> dict:
        """Write into a sandbox, or with sandbox None, write and commit in one step."""
        if not cube:
            raise ApiError("write_cells needs a cube.", _seen_cube_names(self._model(sandbox)), "Name the cube to write to.")
        if sandbox is None:
            return self._write_and_commit(cube, cells, op_id, spread, mode, shape_from)
        sb = self._sandbox(sandbox)
        if op_id and op_id in sb.ops:
            return {**sb.ops[op_id], "replayed": True}
        if mode not in WRITE_MODES:
            raise ApiError(f"Unknown mode {mode!r}.", WRITE_MODES,
                           "Use 'set' to make each cell or total equal the value, 'add' to add the value to what is there, "
                           "or 'scale' to multiply what is there by the value.")
        if mode == "scale" and spread is None:
            spread = "proportional"  # scaling a total keeps its shape
        if shape_from and spread != "proportional":
            raise ApiError("shape_from only applies to a proportional spread.", ["proportional"],
                           "Pass spread='proportional' together with shape_from.")
        c = self._cube(cube, sandbox)
        if not cells or len(cells) > (dimload.WRITE if self._loading else 1000):
            raise ApiError(f"write_cells takes 1 to 1000 cells, not {len(cells or [])}.", None, "Split the write into batches.")
        planned: Dict[Coord, Optional[Decimal]] = {}
        spreads = []
        patterns: Dict[CellKey, dict] = {}
        levels = cube_levels(c.dims, c.name)  # security step 2: every cell written needs write
        with localcontext(DECIMAL_CONTEXT):
            for item in cells:
                if not isinstance(item, Mapping) or "cell" not in item or "value" not in item:
                    raise ApiError("Each item must have 'cell' and 'value'.", ["cell", "value"],
                                   'Give items like {"cell": {"Account": "Sales", ...}, "value": "100.00"}.')
                coord = self._coord(c, item["cell"])
                if levels is not None and cell_level(levels, coord) < 2:
                    raise self._unwritable_cell(c, coord, levels)
                if c.cell_type(coord).kind == "text":
                    _check_text_write(c, coord, mode, spread)
                if c.is_leaf_coord(coord):
                    number = c.check_input(coord, None) if mode == "scale" else c.check_input(coord, item["value"])
                    if mode == "add":
                        current = planned[coord] if coord in planned else sb.engine.leaf[c.name].get(coord)
                        number = c.check_input(coord, (current or Decimal(0)) + (number or Decimal(0)))
                    elif mode == "scale":
                        current = planned[coord] if coord in planned else sb.engine.leaf[c.name].get(coord)
                        number = c.check_input(coord, _scaled(current or Decimal(0), item["value"], c.cell_type(coord)))
                    planned[coord] = number
                else:
                    parts, shares, filled = self._spread(sb, c, coord, item["value"], spread, mode, shape_from)
                    denied = 0 if levels is None else sum(1 for k in parts if cell_level(levels, k) < 2)
                    if denied:
                        raise ApiError(f"The spread onto {_label(c, coord)} would change {denied} cells you may not write.", None,
                                       "A spread changes every cell under the total, so it needs write on all of them. Write the cells you may write instead, or ask a model admin to change the grants.")
                    if shares is not None:
                        patterns[(c.name, coord)] = {"shares": shares, "method": spread, "op_id": op_id,
                                                     **({"shape_from": dict(shape_from)} if shape_from else {})}
                    entry = {"cell": c.names(coord), "total_was": _out(sb.engine.value(c.name, coord)),
                             "value": _out(Decimal(str(item["value"])) if mode == "scale" else _spread_total(c, coord, item["value"])),
                             "method": spread,
                             "mode": mode, "leaf_cells": len(parts), "new_cells": filled,
                             "cleared": sum(1 for v in parts.values() if v is None)}
                    if shape_from:
                        entry["shape_from"] = dict(shape_from)
                    spreads.append(entry)
                    planned.update(parts)
            # Every value, spread results included, must be storable before anything is applied.
            for coord, value in planned.items():
                c.check_input(coord, value)
            if c.kind == "attribute":
                _check_aliases(c, {**sb.engine.leaf[c.name], **planned})
        return self._apply_planned(sb, c, planned, op_id, spreads, patterns)

    def _apply_planned(self, sb: _Sandbox, c: Cube, planned: Dict[Coord, Optional[Decimal]], op_id: Optional[str],
                       spreads: List[dict], patterns: Dict[CellKey, dict], extra: Optional[dict] = None) -> dict:
        """Apply checked writes to a sandbox and answer as write_cells does; `extra` goes after op_id."""
        sandbox = sb.id
        before = {coord: sb.engine.value(c.name, coord) for coord in planned}
        stored = {coord: sb.engine.stored_input(c.name, coord) for coord in planned}
        for coord, value in planned.items():
            sb.engine.write(c.name, coord, value)
        try:
            _check_storable(sb.engine)
            _check_stetted(sb.engine, c, planned)
        except (DataError, ApiError):
            for coord in reversed(list(planned)):  # put the inputs back
                sb.engine.write(c.name, coord, stored[coord])
            raise
        for coord, value in planned.items():
            sb.writes[(c.name, coord)] = _Write(value, op_id)
        sb.validated = None
        sb.patterns.update(patterns)
        sb.spread_here.update(patterns)
        for entry in spreads:
            entry["total_now"] = _out(sb.engine.value(c.name, c.coord(entry["cell"])))
        result = {"context": self._context(c, sandbox), "op_id": op_id, **(extra or {}), "written": len(planned)}
        if len(planned) <= WRITE_ECHO_LIMIT:
            result["cells"] = [self._cell_out(c, coord, value) | {"was": _out(before[coord])} for coord, value in planned.items()]
            result = _with_fixed(result, "cells")
        else:
            result["cleared"] = sum(1 for v in planned.values() if v is None)
            result["note"] = "Cells are not listed for larger writes; diff_sandbox shows them."
        if spreads:
            result["spreads"] = spreads
            result = _spreads_same(result)
        if c.kind == "attribute" and any(c.dims[0].attribute_defs[c.dims[1].elements[k[1]].name][0] == "alias" for k in planned):
            result["aliases_note"] = "Alias changes take effect as names when the sandbox commits."
        if op_id:
            sb.ops[op_id] = result
        return result

    def _shape(self, engine: IncrementalEngine, c: Cube, coord: Coord, shape_from: Mapping[str, str],
               under, factor) -> Dict[Coord, Decimal]:
        """The pattern for a proportional spread taken from another slice: the inputs under the
        target with the shape_from elements swapped in, mapped back onto the target's cells.
        A leaf swaps for a leaf; a total swaps for a total of the same shape (FY2025 for FY2026),
        its leaves matched in outline order."""
        maps = {}
        for d, e in shape_from.items():
            p = c.dim_index(d)
            maps[p] = _parallel_leaves(c.dims[p], resolve_seen(c.dims[p], e).id, coord[p])
        shape = list(coord)
        for p, m in maps.items():
            shape[p] = resolve_seen(c.dims[p], shape_from[c.dims[p].name]).id
        if c.cell_type(tuple(shape)).kind == "text":
            raise ApiError(f"The shape slice {_label(c, tuple(shape))} holds text, which has no amounts to follow.", SPREAD_METHODS,
                           "Choose a shape_from slice of numbers, or use spread='equal'.")
        shape_weights = [dim.leaves_under(e) for dim, e in zip(c.dims, shape)]
        pattern = {}
        for k in sorted(engine.inputs[c.name]):  # sorted: responses must not depend on set order
            if all(k[p] in w for p, w in enumerate(shape_weights)):
                target = list(k)
                for p, m in maps.items():
                    target[p] = m[k[p]]
                if _number(engine.leaf[c.name][k]):
                    pattern[tuple(target)] = engine.leaf[c.name][k]
        pattern = dict(sorted(pattern.items()))
        if not pattern:
            raise ApiError(f"The shape slice {_label(c, tuple(shape))} has no inputs to take a pattern from.", SPREAD_METHODS,
                           "Choose a shape_from slice with data, or use spread='equal'.")
        for k in pattern:
            c.check_input(k, None)  # every mapped cell must be able to hold input
        return pattern

    def _spread(self, sb: _Sandbox, c: Cube, coord: Coord, value, method: Optional[str], mode: str = "set",
                shape_from: Optional[Mapping[str, str]] = None) -> Tuple[Dict[Coord, Optional[Decimal]], Optional[Dict[Coord, Decimal]], int]:
        """The leaf values a spread writes, the exact shares it allocated by (remembered so a
        later spread can repeat the pattern with spread='last_pattern'; None when there is no
        pattern to remember), and how many of the cells it fills held no input before."""
        weights = [dim.leaves_under(e) for dim, e in zip(c.dims, coord)]
        count = 1
        for w in weights:
            count *= len(w)
        if method not in SPREAD_METHODS:
            leaves = [f"{d.name}: {', '.join(d.elements[x].name for x in list(w)[:5])}{' ...' if len(w) > 5 else ''}"
                      for d, w, e in zip(c.dims, weights, coord) if not d.is_leaf(e)]
            raise ApiError(f"Cell {_label(c, coord)} is a total; writing it needs a spread method (got {method!r}). "
                           f"It covers {count} leaf cells ({'; '.join(leaves)}).",
                           SPREAD_METHODS,
                           "Pass spread='proportional' to follow the existing inputs (or another slice's with shape_from), "
                           "'equal' to give every leaf the same share, 'repeat' to give every leaf the value itself, "
                           "or write the leaf cells directly.")
        if method == "repeat" and mode == "scale":
            raise ApiError("spread='repeat' writes the value itself into every leaf, so it cannot take mode 'scale'.", ["set", "add"],
                           "Use mode 'set' or 'add' with repeat, or scale the total with spread='proportional'.")
        odd = [(d.name, d.elements[x].name, w) for d, ws in zip(c.dims, weights) for x, w in ws.items() if w not in (1, -1)]
        if odd:
            dname, leaf, w = odd[0]
            raise ApiError(f"Cell {_label(c, coord)} is a total whose leaves carry weights other than 1 and -1 "
                           f"(for example {leaf} in {dname} with weight {weight_text(w)}), so it cannot be spread onto yet.",
                           None, "Write the leaf cells directly, or spread onto a total whose leaves all weigh 1 or -1.")
        numeric = c.cell_type(coord)
        if mode == "scale":
            total = _scaled(Decimal(str(sb.engine.value(c.name, coord) or 0)), value, numeric)
        else:
            given = _spread_total(c, coord, value)
            total = Decimal(0) if given is None else given
        engine = sb.engine
        under = lambda k: all(k[p] in w for p, w in enumerate(weights))  # noqa: E731
        factor = lambda k: _prod(weights[p][k[p]] for p in range(len(k)))  # noqa: E731
        calculated = sorted(k for k, v in engine.leaf[c.name].items() if v and k not in engine.inputs[c.name] and under(k))
        if calculated:
            raise ApiError(f"Cell {_label(c, coord)} includes cells calculated by rules, so a spread cannot set it exactly.",
                           [_label(c, k) for k in calculated[:5]],
                           "Spread an input measure instead (for example the local amount the rule reads).")
        existing = {k: engine.leaf[c.name][k] for k in sorted(engine.inputs[c.name]) if under(k) and _number(engine.leaf[c.name][k])}
        remembered = sb.patterns.get((c.name, coord))
        if method == "last_pattern":
            if remembered is None:
                raise ApiError(f"Cell {_label(c, coord)} has not been spread before, so there is no pattern to repeat.",
                               ["proportional", "equal"],
                               "Spread it once with 'proportional' (optionally with shape_from) or 'equal'; later spreads can repeat that pattern.")
            shares = dict(remembered["shares"])
        elif method == "proportional":
            if shape_from:
                basis = self._shape(engine, c, coord, shape_from, under, factor)
            else:
                basis = existing
            current = sum(factor(k) * v for k, v in basis.items())
            if (not basis or current == 0) and mode != "scale" and total == 0:
                # Zero onto a total with nothing to follow: 'set' clears whatever inputs are
                # there, 'add' changes nothing. No pattern is remembered (None), so an earlier
                # one stays for last_pattern.
                return ({k: None for k in existing} if mode == "set" else {}), None, 0
            if not basis or current == 0:
                hint = ("This total was spread before: spread='last_pattern' repeats that pattern, even after a spread to zero. "
                        if remembered else "")
                raise ApiError(f"Cell {_label(c, coord)} has no existing inputs to follow (its total is empty).", SPREAD_METHODS,
                               hint + "Use shape_from to follow a slice that has data (for example {\"Scenario\": \"Actual\"}). "
                               "spread='equal' or 'repeat' fills every combination under the total, up to "
                               f"{(sb.model or self.model).settings['max_new_spread_cells']} empty cells (the model's max_new_spread_cells); "
                               "or write leaf cells directly.")
            shares = {k: v / current for k, v in basis.items()}
        else:
            if count > MAX_SPREAD_CELLS:
                raise ApiError(f"Spreading {_label(c, coord)} with '{method}' would write {count} leaf cells, over the limit of {MAX_SPREAD_CELLS}.",
                               SPREAD_METHODS, "Spread to a lower total, or use 'proportional' to scale only existing inputs.")
            keys = [tuple(k) for k in itertools.product(*[sorted(w) for w in weights])]
            open_keys = []
            for k in keys:
                try:
                    c.check_input(k, None)
                    open_keys.append(k)
                except DataError:
                    pass
            if not open_keys:
                raise ApiError(f"No leaf cell under {_label(c, coord)} can hold input.", SPREAD_METHODS,
                               "Choose a total over input cells.")
            if method == "repeat":
                shares = None  # every leaf takes the value itself: no shares, no pattern to remember
            else:
                weight_sum = sum(factor(k) for k in open_keys)
                if weight_sum == 0:
                    raise ApiError(f"The leaf weights under {_label(c, coord)} cancel out, so an equal spread is undefined.",
                                   SPREAD_METHODS, "Use 'proportional', or spread to a total without negative weights.")
                shares = {k: Decimal(1) / weight_sum for k in open_keys}
        # Shares are exact and weigh to 1 (sum of factor * share), so the allocation weighs to the value.
        new = {k: total for k in open_keys} if shares is None else {k: s * total for k, s in shares.items()}
        types = {c.cell_type(k) for k in new}
        if len(types) != 1 or numeric.kind != "fixed" or next(iter(types)) != numeric:
            raise ApiError(f"Cell {_label(c, coord)} covers cells of different or float types, which cannot be spread.",
                           sorted(str(t) for t in types), "Spread a total over a single fixed-point measure.")
        quantum = Decimal(1).scaleb(-numeric.scale)
        if total != total.quantize(quantum):
            raise ApiError(f"Value {total} has more decimals than the cell type {numeric} allows.", None,
                           f"Round it to {numeric.scale} decimal places.")
        rounded = new if shares is None else _largest_remainder(new, total, quantum, factor)
        if mode == "add":
            # The allocation lands on top of what is there; other cells are untouched.
            result = {k: existing.get(k, Decimal(0)) + v for k, v in rounded.items()}
        else:
            # The allocation replaces the total: inputs it does not reach are cleared.
            result = dict(rounded)
            for k in existing:
                result.setdefault(k, Decimal(0))
        # Spread safety: a spread may fill only so many cells that
        # hold no input, so a spread into an empty area cannot explode the data.
        filled = sum(1 for k, v in result.items() if v != 0 and k not in existing)
        limit = (sb.model or self.model).settings["max_new_spread_cells"]
        if filled > limit:
            raise ApiError(f"Spreading {_label(c, coord)} with '{method}' would fill {filled} empty cells, "
                           f"over this model's limit of {limit} (its max_new_spread_cells setting).", SPREAD_METHODS,
                           "Use shape_from to follow a slice that has data (for example {\"Scenario\": \"Actual\"}), "
                           "spread onto a lower total, or write the leaf cells directly.")
        return {k: (None if v == 0 else v) for k, v in result.items()}, shares, filled

    # ----- 7. diff_sandbox ----------------------------------------------------------------
    def _writes_in_base(self, sandbox: str) -> Dict[CellKey, CellKey]:
        """A sandbox's written cells as the base numbers them (its own key for each); cells of
        elements and cubes the base does not have are left out."""
        move = _Move(self._model(sandbox), self.model)
        out = {}
        for k in self._sandbox(sandbox).writes:
            to = move.key(k)
            if to is not None:
                out[to] = k
        return out

    def _reshape_history(self, sb: "_Sandbox", version: int) -> None:
        """restructure_cube (Dec 6): the cell histories and spread patterns of a cube whose
        dimensions the commit changes move to its new cells (an added dimension's at its
        added_at element), under the cube's name as the base has it. Inputs and histories with
        nowhere to go (Dec 7: on the elements a remove drops) are set aside under the version,
        each input's history ending with its drop. Before the renames (_rename_history), which
        rename what this keeps."""
        if sb.model is None:
            return
        move = _Move(self.model, sb.model)
        inputs: Optional[Dict[str, Dict[Coord, object]]] = None
        for name, oc in self.model.cubes.items():
            # Dec 8: a shape of False (a remove with keep sum) moves no cell: every one is set aside
            if oc.kind == "input" or move.cube(name) is None or move._shape(name) is None:
                continue
            if inputs is None:
                inputs = self.base.input_cells()
            names = lambda k: tuple(d.elements[e].name for d, e in zip(oc.dims, k))  # noqa: E731
            cells = {k: v for k, v in (inputs.get(name) or {}).items() if move.coord(name, k) is None}
            history: Dict[Coord, List[dict]] = {}
            for key in [k for k in self.history if k[0] == name]:
                entries = self.history.pop(key)
                to = move.coord(name, key[1])
                if to is not None:
                    self.history[(name, to)] = entries
                else:
                    history[key[1]] = entries
            for k, v in cells.items():
                history.setdefault(k, []).append({"version": version, "sandbox": sb.id, "op_id": None, "old": v, "new": None})
            if history:
                self.set_aside.setdefault(version, {})[name] = {
                    "dimensions": [d.name for d in oc.dims], "history": {names(k): history[k] for k in sorted(history)}}
        for name in self.model.cubes:
            if move.cube(name) is None or move._shape(name) is None:
                continue
            for key in [k for k in self.patterns if k[0] == name]:
                p = self.patterns.pop(key)
                to, q = move.coord(name, key[1]), move.pattern(name, p)
                if to is not None and q is not None:
                    self.patterns[(name, to)] = q

    def _rename_history(self, ops: Sequence[dict]) -> None:
        """Cell histories follow the cubes the operations rename (Dec 5): a history is kept under
        its cube's name, so once a name passed to another cube (a retirement, a restore), a
        history left under the old name was read as the other cube's (the Rust server keys it
        by the cube's place in the model)."""
        for op in ops:
            if op["op"] != "rename" or op["kind"] not in ("cube", "dimension"):
                continue
            a, b = op["from"], " ".join(str(op["to"]).split())
            pairs = ([(a, b), (input_cube_name(a), input_cube_name(b))] if op["kind"] == "cube"
                     else [(attribute_cube_name(a), attribute_cube_name(b))])
            for x, y in pairs:
                moved = [k for k in self.history if normalise(k[0]) == normalise(x)]
                entries = {k: self.history.pop(k) for k in moved}
                for (_, coord), e in entries.items():
                    self.history[(y, coord)] = e

    def _history_in_order(self) -> List[Tuple[CellKey, list]]:
        """Cell histories by cube (in model order), then cell: the order reverts and base changes
        list cells in, which does not depend on how a history is stored (the Rust server keeps a
        load's history in a file of its own)."""
        position = {name: i for i, name in enumerate(self.model.cubes)}
        return sorted(self.history.items(), key=lambda kv: (position.get(kv[0][0], len(position)), kv[0][1]))

    def _base_changes_since(self, version: int) -> Dict[CellKey, dict]:
        changes: Dict[CellKey, dict] = {}
        for key, entries in self._history_in_order():
            for e in entries:
                if e["version"] > version:
                    changes[key] = e
        return changes

    def diff_sandbox(self, sandbox: str, against: Optional[str] = None, cells: Optional[Sequence[Mapping]] = None,
                     cube: Optional[str] = None, limit: int = 50) -> dict:
        sb = self._sandbox(sandbox)
        other_engine = self._engine(against)
        # The other side may lack elements and cubes this sandbox added (or number its own others): cells go by name.
        move = _Move(self._model(sandbox), self._model(against) if against else self.model)

        def theirs_at(cname: str, coord: Coord) -> object:
            to = move.key((cname, coord))
            return None if to is None else other_engine.value(to[0], to[1])

        limit = max(1, min(int(limit), MAX_ROWS))
        # Dec 8: numbers brought back past a remove are counted below, not listed (as in Rust)
        written = sorted(((k, w) for k, w in sb.writes.items() if not (w.brought or w.summed)), key=lambda kv: (kv[0][0], kv[0][1]))
        theirs_writes: dict = {}
        if against:
            theirs_writes, _ = _Move(self._model(against), self._model(sandbox)).keys(
                {k: w for k, w in self._sandbox(against).writes.items() if not (w.brought or w.summed)})
            written = sorted({**dict(written), **theirs_writes}.items(), key=lambda kv: (kv[0][0], kv[0][1]))
        changes, unread = [], 0
        limited_view = VIEWER.get() is not None  # security step 3: cells the caller may not read are counted, never named or valued
        for (cname, coord), w in written:
            c = self._model(sandbox).cube(cname)  # a cube the sandbox deleted too: its writes stay with it, hidden (as in Rust)
            mine, theirs = sb.engine.value(cname, coord), theirs_at(cname, coord)
            if any(d.elements[e].deleted for d, e in zip(c.dims, coord)):
                # A stale write on an element deleted since: no cell holds it, it stays until a refresh
                # (as in Rust); each side shows its own (Dec 5: the other sandbox's showed as this one's).
                mine = sb.writes[(cname, coord)].value if (cname, coord) in sb.writes else None
                if (cname, coord) in theirs_writes:
                    theirs = theirs_writes[(cname, coord)].value
            if mine != theirs and limited_view and _coord_hidden(c, coord):
                unread += 1
            elif mine != theirs:
                changes.append({"cube": cname, "cell": c.names(coord), "sandbox": _out(mine),
                                "against": _out(theirs), "op_id": w.op_id})
        result = {"context": self._context(None, sandbox), "against": against or "base", "changed_inputs": len(changes) + unread,
                  "changes": changes[:limit], **({"changes_you_cannot_read": unread} if unread else {})}
        result = _with_fixed(result, "changes")
        if len(changes) > limit:
            result["truncated"] = f"{len(changes)} changed inputs, showing {limit}. Raise limit (up to {MAX_ROWS})."
        if not against:
            moved = self._base_changes_since(sb.base_version)
            in_base = self._writes_in_base(sandbox)
            conflicts = [k for k in moved if k in in_base]
            shown_moved = list(moved.items())
            if limited_view:
                shown_moved = [(k, e) for k, e in shown_moved if not _coord_hidden(self.model.cube(k[0]), k[1])]
                if len(shown_moved) < len(moved):
                    result["base_changes_you_cannot_read"] = len(moved) - len(shown_moved)
            result["base_changes_since_branch"] = [  # a cube deleted since too
                {"cube": k[0], "cell": self.model.cube(k[0]).names(k[1]), "now": _out(e["new"]), "version": e["version"]}
                for k, e in shown_moved[:limit]
            ]
            shown_conflicts = [k for k in conflicts if not (limited_view and _coord_hidden(self.model.cube(k[0]), k[1]))]
            result["conflicts"] = [{"cube": k[0], "cell": self.model.cube(k[0]).names(k[1])} for k in shown_conflicts[:limit]]
            mine = {op_key(op) for op in sb.structure if op["op"] not in ADD_OPS}
            base_ops = [h for h in self.structure_history if h["version"] > sb.base_version]
            hidden_ops = [h for h in base_ops if (limited_view and _label_hidden(self.model, op_label(h))) or _private_hidden(h)]
            if hidden_ops:
                result["base_structure_you_cannot_read"] = len(hidden_ops)
            if base_ops:
                result["base_structure_since_branch"] = [{"version": h["version"], "op": h["op"], **op_label(h)} for h in base_ops
                                                         if not any(h is x for x in hidden_ops)][:limit]
            ops_met = [op_label(h) for h in base_ops if op_key(h) in mine and not any(h is x for x in hidden_ops)]
            result["conflicts"] += ops_met
            result["conflicts_count"] = len(conflicts) + len(ops_met) + sum(1 for h in hidden_ops if op_key(h) in mine)
        if _brought(sb):
            result["brought_back"] = {"cells": _brought(sb), "note": BROUGHT_NOTE}
        if _summed(sb):
            result["summed"] = {"cells": _summed(sb), "note": SUMMED_NOTE}
        if sb.structure:
            ops = [op for op in sb.structure if not (limited_view and _label_hidden(self._model(sandbox), op))]
            result["structure"] = ops[:limit]
            if len(ops) < len(sb.structure):
                result["structure_you_cannot_read"] = len(sb.structure) - len(ops)
        if cells:
            if not cube:
                raise ApiError("Comparing cells needs the cube they belong to.", _seen_cube_names(self._model(sandbox)), "Pass cube as well as cells.")
            c = self._cube(cube, sandbox)
            compared = []
            for cell in cells[:100]:
                coord = self._coord(c, cell)
                if limited_view and _coord_hidden(c, coord):
                    compared.append({"cell": c.names(coord), "sandbox": _out(NO_ACCESS), "against": _out(NO_ACCESS)})
                    continue
                a, b = sb.engine.value(c.name, coord), theirs_at(c.name, coord)
                entry = {"cell": c.names(coord), "sandbox": _out(a), "against": _out(b)}
                if (isinstance(a, Decimal) or isinstance(b, Decimal)) and not isinstance(a, str) and not isinstance(b, str):
                    entry["difference"] = _out((a or Decimal(0)) - (b or Decimal(0)))
                compared.append(entry)
            result["cells"] = compared
        return result

    # ----- 8. refresh_sandbox -------------------------------------------------------------
    def _structure_clashes(self, sb: "_Sandbox") -> None:
        """A sandbox renaming or deleting an object the base renamed or deleted since it opened: the
        sandbox's change cannot apply, and was silently lost (Dec 5: two sandboxes renamed one
        element, both commits said done, the second rename was gone). Refused, each clash listed."""
        gone: dict = {}
        for h in self.structure_history:
            if h["version"] > sb.base_version:
                hit = removed_object(h)
                if hit is not None:
                    gone.setdefault(hit[0], (h["version"], hit[2]))
        if not gone:
            return
        clashes = []
        for op in sb.structure:
            hit = removed_object(op)
            if hit is not None and hit[0] in gone:
                v, did = gone[hit[0]]
                clashes.append(f"{hit[1]}: this sandbox {hit[2]}, but version {v} {did}.")
        if clashes:
            raise StructureError(f"{len(clashes)} of this sandbox's changes clash with changes committed since it opened.", clashes,
                                 "Take them back with undo_structure (it undoes the latest changes), refresh, and make them again under the "
                                 "current names (describe_model shows them); or discard the sandbox.")

    def refresh_sandbox(self, sandbox: str) -> dict:
        sb = self._sandbox(sandbox)
        self._structure_clashes(sb)
        if sb.base_version == self.version and sandbox not in self.filled_since:
            # Dec 8: nothing committed or filled since its base, so a replay would build the same sandbox;
            # this is the answer it gives.
            sb.validated = None
            return {"context": self._context(None, sandbox), "rebased_from_version": self.version, "rebased_to_version": self.version,
                    "base_changes_applied": 0, "conflicts": [], "conflicts_count": 0, "note": "No conflicts."}
        moved = self._base_changes_since(sb.base_version)
        mine = self._writes_in_base(sandbox)
        conflicts, cell_conflicts, by_cube = [], 0, {}
        by_version: Dict[int, list] = {}  # who made the changes this sandbox's values win over (Dec 8)
        for key in moved:
            if key in mine:
                cell_conflicts += 1
                by_cube[key[0]] = by_cube.get(key[0], 0) + 1
                by_version.setdefault(moved[key]["version"], [moved[key].get("sandbox") or "", 0])[1] += 1
                if len(conflicts) < REFRESH_CONFLICTS_SHOWN:
                    c = self.model.cube(key[0])  # a deleted cube's cells too
                    conflicts.append({"cube": key[0], "cell": c.names(key[1]), "base_now": _out(moved[key]["new"]),
                                      "sandbox_keeps": _out(sb.writes[mine[key]].value)})
        cells_shown = len(conflicts)
        mine = {op_key(op) for op in sb.structure if op["op"] not in ADD_OPS}
        for h in self.structure_history:
            if h["version"] > sb.base_version and op_key(h) in mine:
                last = [op for op in sb.structure if op_key(op) == op_key(h)][-1]
                conflicts.append({**op_label(h), "base_now": _definition(h), "sandbox_keeps": _definition(last)})
        # Over the current base, the writes replayed; with the sandbox's own model when it has one.
        # Raises, leaving the sandbox as it was, if the base's inputs now clash with its rules.
        # Base inputs that now fall in the sandbox's rules are cleared in the sandbox (it wins, as
        # on conflicting cells), and listed.
        rebuilt = _Sandbox(sb.id, sb.name, sb.parent, self.version, sb.engine)
        cleared: List[CellKey] = []
        try:
            writes, _, move = self._replay(rebuilt, sb.structure, sb.writes, self._model(sandbox), cleared)
        except NiisaError as exc:
            raise StructureError(f"This sandbox's structure changes no longer apply over the base at version {self.version}: {exc.problem}",
                                 exc.valid_options, "Take back the change that clashes with undo_structure (it undoes the latest changes), "
                                                    "refresh, then make it again; or discard the sandbox.") from exc
        for key in cleared:
            writes[key] = _Write(None, None)
        dropped = self._writes_to_deleted(writes, rebuilt.model or self.model, sb.base_version)
        if dropped:  # Dec 6: its engine built without them, or a commit carries them into the base (as in Rust)
            gone = {key for key, _ in dropped}
            rebuilt = _Sandbox(sb.id, sb.name, sb.parent, self.version, sb.engine)
            cleared = []
            writes, _, move = self._replay(rebuilt, sb.structure, {k: w for k, w in sb.writes.items() if move.key(k) not in gone},
                                           self._model(sandbox), cleared)
            for key in cleared:
                writes[key] = _Write(None, None)
        for key, _ in dropped:
            writes.pop(key, None)
        sb.writes = writes
        sb.subsets, sb.structure, sb.model, sb.engine = rebuilt.subsets, rebuilt.structure, rebuilt.model, rebuilt.engine
        sb.summed = rebuilt.summed
        previous = sb.base_version
        sb.base_version = self.version
        self.filled_since.discard(sandbox)  # over the base as it is now
        self._move_spreads(sb, move, self.patterns)
        sb.validated = None
        count = cell_conflicts + len(conflicts) - cells_shown
        result = {"context": self._context(None, sandbox), "rebased_from_version": previous, "rebased_to_version": self.version,
                  "base_changes_applied": len(moved), "conflicts": conflicts, "conflicts_count": count,
                  "note": "Sandbox writes win over the base on conflicting cells and subsets; write or save them again to change them."
                          if count else "No conflicts."}
        if cell_conflicts > cells_shown:
            result["note"] += (f" {cell_conflicts} cells conflict; the first {cells_shown} are listed and conflicts_by_cube counts them all "
                               "(diff_sandbox with cells compares any of them).")
            result["conflicts_by_cube"] = dict(sorted(by_cube.items()))
        if cell_conflicts:
            result["conflicts_by_version"] = [{"version": v, "sandbox": f, "cells": n} for v, (f, n) in sorted(by_version.items())]
        if cleared:
            result["inputs_cleared"] = [{"cube": n, "cell": self._model(sandbox).cube(n).names(k), "base_now": _out(self.base.value(n, k))}
                                        for n, k in cleared[:MAX_ROWS]]
            result["inputs_cleared_count"] = len(cleared)
            result["note"] += (f" {len(cleared)} base input{'s' if len(cleared) != 1 else ''} now fall in this sandbox's rules and "
                               "are cleared in it (listed in inputs_cleared); committing clears them in the base.")
        if dropped:
            model = rebuilt.model or self.model
            result["writes_dropped"] = [{"cube": n, "cell": model.cubes[n].names(k), "sandbox_had": _out(w.value), "deleted": why}
                                        for (n, k), (w, why) in dropped[:MAX_ROWS]]
            result["note"] += (f" {len(dropped)} write{'s' if len(dropped) != 1 else ''} went to objects deleted since this sandbox "
                               "opened and are dropped (listed in writes_dropped); none reaches an object made since under the same name.")
        # Dec 8 (the overwrite warning): what this sandbox's values now replace, kept until it
        # commits with keep_mine: true (or is discarded).
        contested = [_contested_cells(n, v, f) for v, (f, n) in sorted(by_version.items())]
        defs = count - cell_conflicts
        if defs:
            contested.append(f"{defs} definition{'' if defs == 1 else 's'} (rules, subsets or labels) changed since it branched")
        if cleared:
            contested.append(f"{len(cleared)} base input{'' if len(cleared) == 1 else 's'} its rules now calculate")
        if contested:
            result["note"] += " Committing replaces them only with keep_mine: true."
            sb.contested += [c for c in contested if c not in sb.contested]
        return result

    def _writes_to_deleted(self, writes: Mapping[CellKey, _Write], model: Model, since: int) -> List[Tuple[CellKey, Tuple[_Write, str]]]:
        """Writes that land on a cube, element or attribute deleted by a commit after version
        `since` (Dec 5, B2): each with why, as "cube 'Copy' was deleted in version 3". A delete's
        own clears are not writes of the sandbox's, and a delete the sandbox made is its own."""
        out = []
        for key, w in writes.items():
            if w.op_id in (DELETED, RETYPED, GROWN):
                continue
            c = model.cubes.get(key[0])
            if c is None:
                continue
            gone = [("cube", None, c.name)] if c.deleted else []
            for d, e in zip(c.dims, key[1]):
                if d.elements[e].deleted:
                    owner = d.name[2:-1] if is_system_name(d.name) and d.name.endswith("_") else None
                    gone.append(("attribute", owner, d.elements[e].name) if owner else ("element", d.name, d.elements[e].name))
            for kind, dname, name in gone:
                why = self._deleted_since(kind, dname, name, since)
                if why:
                    out.append((key, (w, why)))
                    break
        return out

    def _deleted_since(self, kind: str, dname: Optional[str], name: str, since: int) -> Optional[str]:
        """How a deleted object, under its name now, came to be deleted after version `since`."""
        hist = self.structure_history
        for i, h in enumerate(hist):
            if h["version"] <= since or h["op"] != f"delete_{kind}":
                continue
            current = h[kind]
            for later in hist[i + 1:]:
                if later["op"] == "rename" and later["kind"] == kind and normalise(later["from"]) == normalise(current):
                    current = later["to"]
            if normalise(current) == normalise(name):
                what = f"{kind} '{h[kind]}'" + (f" of '{h['dimension']}'" if kind in ("element", "attribute") else "")
                return f"{what} was deleted in version {h['version']}"
        return None

    # ----- 9. validate_sandbox ------------------------------------------------------------
    def validate_sandbox(self, sandbox: str) -> dict:
        sb = self._sandbox(sandbox)
        violations = []
        for (cname, coord), w in sb.writes.items():
            c = self._model(sandbox).cube(cname)  # a cube the sandbox deleted too: its writes stay with it, hidden (as in Rust)
            if w.value is None:
                continue  # clearing an input is always valid, even where a rule now calculates (8b.2: or a leaf became a total; G3: or a revert makes a leaf a total again)
            try:
                c.check_input(coord, w.value)
            except NiisaError as exc:
                violations.append({"cube": cname, "cell": c.names(coord), "problem": exc.problem, "suggestion": exc.suggestion})
        for c in {self._model(sandbox).cube(n) for n, _ in sb.writes}:
            if c.kind == "attribute" and not c.deleted:
                final = {**self.base.leaf.get(c.name, {}), **{k: w.value for (n, k), w in sb.writes.items() if n == c.name}}
                problem = c.dims[0].alias_problem({k: v for k, v in final.items() if v is not None})
                if problem:
                    violations.append({"cube": c.name, "problem": problem[0], "suggestion": problem[1]})
        if sb.base_version != self.version:
            violations.append({"problem": f"The base moved from version {sb.base_version} to {self.version} since this sandbox branched.",
                               "suggestion": "Run refresh_sandbox, review any conflicts, then validate again."})
        warnings = [] if sb.writes or sb.structure else ["The sandbox has no writes; committing it changes nothing."]
        sb.validated = len(sb.writes) if not violations else None
        found = self._rule_warnings(sandbox)
        unread = 0
        if VIEWER.get() is not None:  # security step 3: counted, never named or valued
            model = self._model(sandbox)
            shown = [v for v in violations if not self._hidden_cell(model, v.get("cube"), v.get("cell"))]
            unread, violations = len(violations) - len(shown), shown
            for w in found:
                examples = [x for x in w["examples"]
                            if not self._hidden_cell(model, w["cube"], x.get("cell")) and not _names_hidden(lambda cu, ce: self._hidden_cell(model, cu, ce), x)]
                if len(examples) < len(w["examples"]):
                    w["examples_you_cannot_read"] = len(w["examples"]) - len(examples)
                    w["examples"] = examples
        return {"context": self._context(None, sandbox), "valid": not violations and not unread, "violations": violations,
                **({"violations_you_cannot_read": unread} if unread else {}),
                "warnings": warnings, **({"rule_warnings": found} if found else {}),
                "checks": ["every write is a valid input", "sandbox is current with the base", RULE_CHECK],
                "note": "The model defines no validation rules yet; only the listed checks ran."}

    def _rule_warnings(self, sandbox: str) -> List[dict]:
        """Rule cells the sandbox leaves empty although they exist (their rule's condition holds:
        a driver has a value), because the rule divides by an empty divisor or reads an empty cell
        of another cube, such as a blank attribute. Only cells that were not already so in the
        base: what this sandbox's changes did. Per rule, in model order: the count and the first
        few by coordinate, with what each read. Only fixed-type leaf cells, the ones an engine
        stores: a float rule (a ratio) is calculated on read, so checking it would mean
        evaluating every one; explain_cell's trace finds its breaks, and the stored rules
        feeding it are checked."""
        sb = self._sandbox(sandbox)
        model, engine = self._model(sandbox), sb.engine
        data = engine.input_cells()
        evaluator = None
        found = []
        to_base = _Move(model, self.model)

        def in_base(cube: Cube, c: Coord) -> bool:
            at = to_base.key((cube.name, c))
            return at is not None and _exists_empty(self.base, self.model.cubes[at[0]], at[1])

        for cube in model.cubes.values():
            for rule in cube.rules:
                cells = sorted(c for c in engine.rule_cells.get((cube.name, rule.name), ())
                               if cube.cell_type(c).kind == "fixed" and _exists_empty(engine, cube, c) and not in_base(cube, c)
                               and not any(d.elements[e].deleted for d, e in zip(cube.dims, c)))  # Dec 5: no name reaches a deleted element
                if not cells:
                    continue
                evaluator = evaluator or Evaluator(model, data)
                broken = [(c, b) for c in cells for b in [evaluator.rule_break(cube, c, rule)] if b]
                if not broken:
                    continue
                examples = []
                for c, (reason, read) in broken[:RULE_WARNING_EXAMPLES]:
                    example = {"cell": cube.names(c), "reason": reason}
                    if read:
                        other, k = read
                        names = k if isinstance(k, dict) else other.names(k)  # a lookup naming no element gives names (4b.3a)
                        example["reads"] = {"cube": other.name, "cell": names}
                        if other.kind == "attribute" and reason == "empty lookup":
                            example["blank_attribute"] = {"dimension": other.of, "element": names[other.dims[0].name],
                                                          "attribute": names[other.dims[1].name]}
                    examples.append(example)
                found.append({"cube": cube.name, "rule": rule.name, "cells_left_empty": len(broken), "examples": examples})
        base_pools = _untied_pools(self.base, self.model)
        for (cube_name, rule_name), pools in _untied_pools(engine, model).items():
            # Only what this sandbox changed: a pool already so in the base, by its names, is not reported.
            known = {(pc, tuple(sorted(v[0].items()))): v[1:] for (pc, _), v in base_pools.get((cube_name, rule_name), {}).items()}
            new = [(k, v) for k, v in sorted(pools.items()) if known.get((k[0], tuple(sorted(v[0].items())))) != v[1:]]
            if not new:
                continue
            examples = []
            for (pc, coord), (_, value, allocated) in new[:RULE_WARNING_EXAMPLES]:
                pool_cube = model.cubes[pc]
                scale = pool_cube.cell_type(coord).scale
                show = lambda d: str(d.quantize(Decimal(1).scaleb(-scale)))  # noqa: E731
                examples.append({"pool": {"cube": pc, "cell": pool_cube.names(coord)}, "value": show(value), "allocated": show(allocated),
                                 "left": show(value - allocated),
                                 "reason": "no part reads it: its driver total is empty or 0" if allocated == 0 else
                                           "the parts fall short: the driver total is not the sum of the parts' drivers"})
            found.append({"cube": cube_name, "rule": rule_name, "pools_not_allocated": len(new), "examples": examples})
        return found

    # ----- 10. commit_sandbox -------------------------------------------------------------
    def _write_and_commit(self, cube, cells, op_id, spread, mode, shape_from) -> dict:
        """write_cells without a sandbox: a private sandbox, written and committed in one step.
        Nothing is committed if any cell fails its checks."""
        return self._direct("direct write", cube, op_id,
                            lambda sid: self.write_cells(sid, cube, cells, op_id=op_id, spread=spread, mode=mode, shape_from=shape_from))

    # ----- copy_slice (8a.5d) ----------------------------------------------------------------
    COPY_MODES = ["set", "add"]

    def copy_slice(self, cube: str, source: Optional[Mapping[str, str]], target: Optional[Mapping[str, str]],
                   sandbox: Optional[str] = None, filter: Optional[Mapping[str, str]] = None, factor: object = None,
                   mode: str = "set", op_id: Optional[str] = None) -> dict:
        """Copy a slice's numeric inputs onto another slice (a year, a version, an entity), times
        factor; mode 'set' makes the target slice the copy, 'add' adds it on top. Without a sandbox,
        written and committed in one step."""
        if not cube:
            raise ApiError("copy_slice needs a cube.", _seen_cube_names(self._model(sandbox)), "Name the cube to copy in.")
        if sandbox is None:
            return self._direct("copy slice", cube, op_id, lambda sid: self.copy_slice(cube, source, target, sid, filter, factor, mode, op_id))
        sb = self._sandbox(sandbox)
        if op_id and op_id in sb.ops:
            return {**sb.ops[op_id], "replayed": True}
        if mode not in self.COPY_MODES:
            raise ApiError(f"Unknown mode {mode!r}.", self.COPY_MODES,
                           "Use 'set' to make the target slice a copy of the source, or 'add' to add the source on top of it.")
        c = self._cube(cube, sandbox)
        if not isinstance(source, Mapping) or not isinstance(target, Mapping) or not source:
            raise ApiError("copy_slice needs source and target, each {dimension: element} over the same dimensions.", ["source", "target"],
                           'Give, for example, source {"Year": "2025"} and target {"Year": "2026"}.')
        src = {c.dim_index(d): resolve_seen(c.dims[c.dim_index(d)], e).id for d, e in source.items()}
        dst = {c.dim_index(d): resolve_seen(c.dims[c.dim_index(d)], e).id for d, e in target.items()}
        if set(src) != set(dst):
            raise ApiError("source and target must name the same dimensions.", [c.dims[p].name for p in sorted(set(src) | set(dst))],
                           "Name each dimension that changes in both, e.g. source {\"Version\": \"Actual\", \"Year\": \"2025\"} "
                           "and target {\"Version\": \"Budget\", \"Year\": \"2026\"}.")
        where = {c.dim_index(d): resolve_seen(c.dims[c.dim_index(d)], e).id for d, e in (filter or {}).items()}
        both = sorted(set(where) & set(src))
        if both:
            raise ApiError(f"Dimension '{c.dims[both[0]].name}' is in source and target, so it cannot also be in filter.",
                           [c.dims[p].name for p in both], "Leave it out of filter.")
        f = None
        if factor is not None and factor != "":
            try:
                f = Decimal(str(factor))
            except InvalidOperation:
                f = None
            if f is None or not f.is_finite():
                raise ApiError(f"Factor {factor!r} is not a number.", None, 'Give a factor such as "1.05" for 5% more, or leave it out.')
        maps = {p: _parallel_leaves(c.dims[p], src[p], dst[p], "copy_slice") for p in sorted(src)}

        def under(fixed: Dict[int, int]):
            return {p: c.dims[p].leaves_under(e) for p, e in {**where, **fixed}.items()}

        def inside(k: Coord, weights) -> bool:
            return all(k[p] in w for p, w in weights.items())

        src_w, dst_w = under(src), under(dst)
        leaf = sb.engine.leaf[c.name]
        fixed = lambda k: c.cell_type(k).kind == "fixed"  # noqa: E731 (text and float cells are left as they are)
        sources = [k for k in _shown_inputs(sb.engine, c) if inside(k, src_w) and fixed(k)]
        if not sources:
            raise ApiError("The source slice has no number inputs to copy.", None,
                           "Check source and filter with read_slice; only input cells are copied, not rule results or totals.")
        planned: Dict[Coord, Optional[Decimal]] = {}
        with localcontext(DECIMAL_CONTEXT):
            for k in sources:
                to = list(k)
                for p, m in maps.items():
                    to[p] = m[k[p]]
                to = tuple(to)
                value = leaf[k] if f is None else _scaled(leaf[k], f, c.cell_type(to))
                if mode == "add":
                    current = planned[to] if to in planned else leaf.get(to)
                    value = (current if _number(current) else Decimal(0)) + value
                planned[to] = c.check_input(to, value)
            if mode == "set":
                for k in sorted(sb.engine.inputs[c.name]):
                    if k not in planned and inside(k, dst_w) and fixed(k):
                        planned[k] = None
            if len(planned) > MAX_COPY_CELLS:
                raise ApiError(f"This copy writes {len(planned)} cells; copy_slice writes at most {MAX_COPY_CELLS} in one call.", None,
                               "Narrow it with filter (for example one entity or version at a time), or load a file with load_data.")
        levels = cube_levels(c.dims, c.name)  # security step 2: sources need read, every cell written needs write
        if levels is not None:
            unread = sum(1 for k in sources if cell_level(levels, k) < 1)
            if unread:
                raise ApiError(f"You may not read {unread} of the source cells.", None, "Narrow the copy with filter to cells your roles may read and write, or ask a model admin to change the grants.")
            unwritten = sum(1 for k in planned if cell_level(levels, k) < 2)
            if unwritten:
                raise ApiError(f"You may not write {unwritten} of the cells this copy would change.", None, "Narrow the copy with filter to cells your roles may read and write, or ask a model admin to change the grants.")
        planned = dict(sorted(planned.items()))
        extra = {"source": {c.dims[p].name: c.dims[p].elements[e].name for p, e in sorted(src.items())},
                 "target": {c.dims[p].name: c.dims[p].elements[e].name for p, e in sorted(dst.items())},
                 **({"filter": {c.dims[p].name: c.dims[p].elements[e].name for p, e in sorted(where.items())}} if where else {}),
                 **({"factor": str(f)} if f is not None else {}), "mode": mode, "source_cells": len(sources)}
        return self._apply_planned(sb, c, planned, op_id, [], {}, extra)

    def _direct(self, name: str, cube: str, op_id: Optional[str], run) -> dict:
        """A call without a sandbox: a private sandbox, run and committed in one step."""
        if op_id and _op_key(op_id) in self._direct_ops:
            return {**self._direct_ops[_op_key(op_id)], "replayed": True}
        sid = self.create_sandbox(name=name)["sandbox"]
        try:
            result = run(sid)
            done = self.commit_sandbox(sid)
        except NiisaError:
            self.sandboxes.pop(sid, None)
            raise
        result = {**result, "context": self._context(self._cube(cube), None), "committed_version": done["version"],
                  "cells_changed": done["cells_changed"]}
        result.pop("note", None)
        result.pop("aliases_note", None)  # committed at once: the aliases already resolve
        if op_id:
            self._direct_ops[_op_key(op_id)] = result
        return result

    # ----- load_data (8a.6) -----------------------------------------------------------------
    LOAD_MODES = ["set", "add"]

    def load_data(self, cube: Optional[str] = None, file=None, mode: str = "set", clear: Optional[Mapping[str, str]] = None,
                  round: bool = False, dry_run: bool = False, skip_refused: bool = False, op_id: Optional[str] = None,
                  decimal: Optional[str] = None, loads: Optional[Sequence[Mapping]] = None) -> dict:
        """Load input cells from files in the import folder and commit them in one step (see
        loading.py for the files and the checks on each row). mode 'set' gives each cell the
        file's value (the last row for a cell wins); 'add' adds the rows to what is there. clear
        empties a slice's input cells first. Any refused row loads nothing unless skip_refused.
        `loads` loads several cubes in one commit: a list of {cube, file, mode, clear}."""
        from . import loading
        if loads is None and not cube:
            raise ApiError("load_data needs a cube.", _seen_cube_names(self.model), "Name the cube to load into.")
        if loads is not None and (cube or file is not None or mode != "set" or clear is not None):
            raise ApiError("Give either loads, or cube and file, not both.", ["loads", "cube", "file"],
                           "With loads, give each cube's file, mode and clear inside its entry.")
        if op_id and _op_key(op_id) in self._direct_ops:
            return {**self._direct_ops[_op_key(op_id)], "replayed": True}
        if loads is None:
            items = [{"cube": cube, "file": file, "mode": mode, "clear": clear}]
        else:
            items = self._load_items(loads)
        cubes: List[Cube] = []
        for item in items:
            if item["mode"] not in self.LOAD_MODES:
                raise ApiError(f"Unknown mode {item['mode']!r}.", self.LOAD_MODES,
                               "Use 'set' to give each cell the file's value, or 'add' to add the file's values to what is there.")
            c = self._cube(item["cube"])
            if c.kind == "attribute":
                raise ApiError(f"Cube '{c.name}' holds attribute values, which load_data does not load.", ["load_dimension", "write_cells"],
                               "Load attribute values with load_dimension: a file with an element column and one column per attribute sets the values of the elements it names (they stay where they are). write_cells suits a few values.")
            if c in cubes:
                raise ApiError(f"Cube '{c.name}' is in loads twice.", [x.name for x in cubes],
                               "Give each cube one entry; its file may be a list of files or a folder.")
            cubes.append(c)
        if decimal is None:
            decimal = str(self.model.settings.get("decimal", "."))
        if decimal not in (".", ","):
            raise ApiError(f"Unknown decimal {decimal!r}.", [".", ","],
                           'Use "," for files that write 1.234,56 (points then group thousands), or "." for 1234.56.')
        files = [self._import_files(item["file"]) for item in items]
        rows: List[List[loading.Row]] = []
        for c, item, its in zip(cubes, items, files):
            mine: List[loading.Row] = []
            for name, path in its:
                try:
                    table = loading.read_table(path)
                except UnicodeDecodeError:
                    raise DataError(f"File '{name}' is not UTF-8 text.", None, "Save it as UTF-8 CSV (or Parquet) with a header row.") from None
                except OSError:
                    raise DataError(f"File '{name}' could not be read.", None, "Save it as UTF-8 CSV (or Parquet) with a header row.") from None
                except Exception:  # pyarrow's errors
                    raise DataError(f"File '{name}' could not be read as Parquet.", None,
                                    "Save it as UTF-8 CSV (or Parquet) with a header row.") from None
                if not table.header:
                    raise DataError(f"File '{name}' is empty.", None, "Give it a header row and one row per cell.")
                try:
                    mine.extend(loading.check_table(c, name, table, item["mode"], round, decimal == ","))
                except ValueError as exc:
                    raise DataError(f"File '{name}' {exc}.", [d.name for d in c.dims] + ["value"],
                                    f"Name one column after each dimension of '{c.name}' and one 'value'; "
                                    f"its header is: {', '.join(table.header)}.") from None
            rows.append(mine)
        every = [r for mine in rows for r in mine]
        refused = self._refused_by_reason(every)
        n_refused = sum(e["rows"] for e in refused.values())
        if n_refused and not skip_refused and not dry_run:
            parts = [f"{reason}: {e['rows']} (first: {e['first'][0]['file']} row {e['first'][0]['row']}: "
                     f"{','.join(e['first'][0]['values'])})" for reason, e in refused.items()]
            comma = next((r for r in every if r.comma), None)
            options = (["round"] if loading.DECIMALS in refused else []) + (["decimal"] if comma else []) + ["skip_refused", "dry_run"]
            suggestion = ("Pass round: true to round values to the cells' decimals (half away from zero). " if loading.DECIMALS in refused else "")
            if comma:
                suggestion += (f"Values such as '{comma.comma}' look like decimal commas: pass decimal: \",\" (or set the model's decimal setting to \",\"). ")
            suggestion += ("Fix the rows, or pass skip_refused: true to load the other rows; dry_run: true lists the refused rows "
                           "by reason without loading.")
            raise DataError(f"{n_refused} of {len(every)} rows were refused, so nothing was loaded: {'; '.join(parts)}.", options, suggestion)
        plans: List[Dict[Coord, object]] = []
        reports: List[dict] = []
        for c, item, its, mine in zip(cubes, items, files, rows):
            clear_at = self._clear_slice(c, item["clear"]) if item["clear"] is not None else None
            planned: Dict[Coord, object] = {}
            if clear_at is not None:
                for coord in sorted(self.base.inputs[c.name]):
                    if all(coord[p] in under for p, under in clear_at.items()) and self.base.value(c.name, coord) is not None:
                        planned[coord] = None
            levels = cube_levels(c.dims, c.name)  # security step 2b: clear empties only cells the caller may write
            unwritten = 0 if levels is None else sum(1 for k in planned if cell_level(levels, k) < 2)
            if unwritten:
                raise ApiError(f"You may not write {unwritten} of the cells clear would empty.", ["clear"], "Narrow clear to cells your roles may write, or ask a model admin to change the grants.")
            cleared = set(planned)
            with localcontext(DECIMAL_CONTEXT):
                for r in mine:
                    if r.refused:
                        continue
                    cleared.discard(r.coord)
                    if item["mode"] == "add":
                        current = planned[r.coord] if r.coord in planned else self.base.value(c.name, r.coord)
                        planned[r.coord] = (current or Decimal(0)) + (r.value or Decimal(0))  # type: ignore[operator]
                    else:
                        planned[r.coord] = r.value
                if item["mode"] == "add":
                    for coord, value in planned.items():
                        planned[coord] = c.check_input(coord, value)
            plans.append(planned)
            mine_refused = self._refused_by_reason(mine)
            n = sum(e["rows"] for e in mine_refused.values())
            report: dict = {"files": [name for name, _ in its], "rows": len(mine), "loaded": len(mine) - n, "refused": n}
            if mine_refused:
                report["refused_by_reason"] = mine_refused
            if round:
                report["rounded"] = sum(1 for r in mine if r.rounded and not r.refused)
            if item["clear"] is not None:
                report["cleared"] = len(cleared)
            report["cells_changed"] = sum(1 for coord, value in planned.items() if self.base.value(c.name, coord) != value)
            reports.append(report)
        changed = sum(r["cells_changed"] for r in reports)
        if loads is None:
            result: dict = {"context": self._context(cubes[0], None), "op_id": op_id, **reports[0]}
            result.pop("cells_changed")
        else:
            result = {"context": self._context(None, None), "op_id": op_id,
                      "loads": [{"cube": c.name, **report} for c, report in zip(cubes, reports)],
                      "rows": len(every), "loaded": len(every) - n_refused, "refused": n_refused}
        if dry_run:
            stop = " As called, the refused rows would stop the load: fix them, or pass round or skip_refused." if n_refused and not skip_refused else ""
            result.update(dry_run=True, cells_changed=changed,
                          note=f"Nothing was loaded (dry_run).{stop} Call again without dry_run to load and commit.")
            return result
        sid = self.create_sandbox(name="load_data")["sandbox"]
        sb = self.sandboxes[sid]
        try:
            for c, planned in zip(cubes, plans):
                for coord, value in planned.items():
                    sb.engine.write(c.name, coord, value)
            _check_storable(sb.engine)
            for c, planned in zip(cubes, plans):
                for coord, value in planned.items():
                    sb.writes[(c.name, coord)] = _Write(value, op_id)  # type: ignore[arg-type]
            done = self.commit_sandbox(sid)
        except NiisaError:
            self.sandboxes.pop(sid, None)
            raise
        result.update(context=self._context(cubes[0] if loads is None else None, None), committed_version=done["version"],
                      cells_changed=done["cells_changed"])
        if op_id:
            self._direct_ops[_op_key(op_id)] = result
        return result

    def load_cube(self, cube: object = None, file=None, description: Optional[str] = None, default_type: Optional[str] = None,
                  round: bool = False, dry_run: bool = False, skip_refused: bool = False, op_id: Optional[str] = None,
                  decimal: Optional[str] = None) -> dict:
        """A new cube and its data from one file (or several with the same columns): the columns
        other than the value column name existing dimensions, in the cube's order. The cube is added
        in a private sandbox and every row checked against it as load_data checks rows; dry_run
        reports and changes nothing. Otherwise the cube is committed and its data loaded with
        load_data (two versions); refused rows stop it before anything is committed, unless
        skip_refused (Nov 28)."""
        from . import loading
        if op_id and _op_key(op_id) in self._direct_ops:
            return {**self._direct_ops[_op_key(op_id)], "replayed": True}
        name = " ".join(cube.split()) if isinstance(cube, str) else ""
        if not name:
            raise ApiError("load_cube needs the new cube's name.", ["cube"], 'Pass cube, like "Traffic".')
        same = next((c for c in self.model.cubes.values() if normalise(c.name) == normalise(name) and not c.deleted), None)
        if same is not None:
            raise ApiError(f"There is already a cube '{same.name}'.", ["load_data"],
                           f"Load into it with load_data (cube '{same.name}'), or give the new cube another name.")
        files = self._import_files(file)
        first, path = files[0]
        try:
            header = loading.read_table(path).header
        except Exception:  # noqa: BLE001 (as load_data reports an unreadable file)
            raise DataError(f"File '{first}' could not be read.", [], "Save it as UTF-8 CSV (or Parquet) with a header row.") from None
        if not header:
            raise DataError(f"File '{first}' is empty.", [], "Give it a header row and one row per cell.")
        keys = [normalise(h) for h in header]
        vcol = next((i for i, k in enumerate(keys) if k in loading.VALUE_COLUMNS), None)
        if vcol is None:
            raise DataError(f"File '{first}' has no 'value' column.", ["value"],
                            f"Name the values' column 'value' (or '#value'); its header is: {', '.join(header)}.")
        live = [d.name for d in self.model.dimensions.values() if not d.deleted and not is_system_name(d.name)]
        dims: List[str] = []
        unknown: List[str] = []
        for i, h in enumerate(header):
            if i == vcol:
                continue
            d = next((x for x in live if normalise(x) == keys[i]), None)
            if d is not None and d in dims:
                raise DataError(f"File '{first}' names dimension '{d}' in two columns.", list(dims), "Give each dimension one column.")
            if d is None:
                unknown.append(h)
            else:
                dims.append(d)
        if unknown:
            options = [m for u in unknown for m in closest(u, live, 3)] or list(live)
            raise DataError(f"File '{first}' has {'a column that is not a dimension' if len(unknown) == 1 else 'columns that are not dimensions'} "
                            f"of the model: {', '.join(chr(39) + u + chr(39) for u in unknown)}.", options,
                            "Load each as a dimension first (load_dimension), or rename the column to the dimension's name. "
                            "Every column but the value column names a dimension of the new cube.")
        if not dims:
            raise DataError(f"File '{first}' has only a value column.", live, "Give it one column per dimension of the new cube and a value column.")
        definition: dict = {"name": name, "dimensions": dims}
        if description is not None:
            definition["description"] = description
        if default_type is not None:
            definition["default_type"] = default_type
        if decimal is None:
            decimal = str(self.model.settings.get("decimal", "."))
        if decimal not in (".", ","):
            raise ApiError(f"Unknown decimal {decimal!r}.", [".", ","],
                           'Use "," for files that write 1.234,56 (points then group thousands), or "." for 1234.56.')
        # The cube in a private sandbox, and every row checked against it.
        sid = self.create_sandbox(name="load_cube")["sandbox"]
        try:
            self.add_cube(definition, sandbox=sid)
            c = self._model(sid).cubes[name]
            rows: list = []
            for fname, fpath in files:
                try:
                    table = loading.read_table(fpath)
                except Exception:  # noqa: BLE001
                    raise DataError(f"File '{fname}' could not be read.", [], "Save it as UTF-8 CSV (or Parquet) with a header row.") from None
                if not table.header:
                    raise DataError(f"File '{fname}' is empty.", [], "Give it a header row and one row per cell.")
                try:
                    rows.extend(loading.check_table(c, fname, table, "set", round, decimal == ","))
                except ValueError as exc:
                    raise DataError(f"File '{fname}' {exc}.", ["value"],
                                    "Every file needs the same columns: one per dimension of the new cube and a value column; "
                                    f"its header is: {', '.join(table.header)}.") from None
        except NiisaError:
            self.discard_sandbox(sid)
            raise
        cells = len({r.coord for r in rows if not r.refused and r.value is not None and r.value != 0})
        refused = self._refused_by_reason(rows)
        n_refused = sum(e["rows"] for e in refused.values())
        result: dict = {"cube": name, "dimensions": dims, "files": [f for f, _ in files], "rows": len(rows), "refused": n_refused}
        if refused:
            result["refused_by_reason"] = refused
        if round:
            result["rounded"] = sum(1 for r in rows if r.rounded and not r.refused)
        if dry_run:
            self.discard_sandbox(sid)
            stop = " As called, the refused rows would stop it: fix them, or pass round or skip_refused." if n_refused and not skip_refused else ""
            result.update(cells=cells, dry_run=True, note=f"Nothing was changed (dry_run).{stop} Call again without dry_run to add the cube and load it.")
            return result
        if n_refused and not skip_refused:
            self.discard_sandbox(sid)
            parts = [f"{reason}: {e['rows']}" for reason, e in refused.items()]
            raise DataError(f"{n_refused} of {len(rows)} rows were refused, so the cube was not added: {'; '.join(parts)}.",
                            ["round", "skip_refused", "dry_run"],
                            "Fix the rows, or pass skip_refused: true to load the other rows; dry_run: true lists the refused rows by reason.")
        result["cube_version"] = self.commit_sandbox(sid)["version"]
        try:
            loaded = self.load_data(cube=name, file=file, round=round, skip_refused=skip_refused, decimal=decimal, op_id=op_id)
        except NiisaError as exc:
            exc.problem = f"Cube '{name}' was added (version {result['cube_version']}) but its data did not load: {exc.problem}"
            raise
        for k in ("context", "committed_version", "cells_changed", "loaded"):
            if k in loaded:
                result[k] = loaded[k]
        return result

    def _load_items(self, loads: object) -> List[dict]:
        """load_data's `loads`, checked: [{cube, file, mode, clear}], mode 'set' unless given."""
        example = 'Write loads like [{"cube": "Sales", "file": "sales.csv"}, {"cube": "Costs", "file": "costs/", "mode": "add"}].'
        if isinstance(loads, (str, Mapping)) or not isinstance(loads, (list, tuple)) or not loads:
            raise ApiError("loads must be a list of {cube, file} objects.", ["cube", "file", "mode", "clear"], example)
        items = []
        for entry in loads:
            if not isinstance(entry, Mapping):
                raise ApiError(f"Each entry in loads must be an object, not {entry!r}.", ["cube", "file", "mode", "clear"], example)
            extra = [k for k in entry if k not in ("cube", "file", "mode", "clear")]
            if extra:
                raise ApiError(f"An entry in loads has an unknown key '{extra[0]}'.", ["cube", "file", "mode", "clear"],
                               "Give each entry a cube and a file, and optionally a mode and a clear slice; the other options apply to the whole call.")
            if not entry.get("cube"):
                raise ApiError("Each entry in loads needs a cube.", _seen_cube_names(self.model), example)
            items.append({"cube": entry["cube"], "file": entry.get("file"), "mode": entry.get("mode", "set"), "clear": entry.get("clear")})
        return items

    @staticmethod
    def _refused_by_reason(rows: list) -> Dict[str, dict]:
        from . import loading
        refused: Dict[str, dict] = {}
        for r in rows:
            if r.refused:
                entry = refused.setdefault(r.refused, {"rows": 0, "first": []})
                entry["rows"] += 1
                if len(entry["first"]) < loading.SHOW:
                    entry["first"].append({"file": r.file, "row": r.number, "values": r.values})
        return refused

    def load_dimension(self, dimension: object = None, file=None, rows: Optional[Sequence[Mapping]] = None, sandbox: Optional[str] = None,
                       move: bool = False, delete: bool = False, dry_run: bool = False, op_id: Optional[str] = None,
                       ignore_columns=None) -> dict:
        """Load a dimension's elements, parents, weights, types and attribute values from a table:
        a file in the import folder (CSV or Parquet) or rows given inline (8b; dimload.py). The
        load is planned as add_dimension, add_attribute, add_elements, move_element (move: true),
        delete_element (delete: true) and write_cells steps, made in `sandbox`, or in a sandbox of
        its own that it commits (dry_run: made, reported and discarded)."""
        from . import loading
        if not isinstance(dimension, str) or not dimension.strip():
            raise ApiError("load_dimension needs the dimension's name.", ["dimension"], "Name the dimension to load (a new name creates it).")
        if (file is None) == (rows is None):
            raise ApiError("Give file (a name in the import folder) or rows, not both.", ["file", "rows"],
                           'Pass file: "accounts.csv", or rows: [{"element": "6001", "parent": "6000", "Description": "Wages"}, ...].')
        if dry_run and sandbox:
            raise ApiError("dry_run works in a sandbox of its own; leave sandbox out.", ["dry_run", "sandbox"], "Leave sandbox out to see what the load would do.")
        if op_id and _op_key(op_id) in self._direct_ops:
            return {**self._direct_ops[_op_key(op_id)], "replayed": True}
        if sandbox:
            self._sandbox(sandbox)
        if rows is not None:
            if not isinstance(rows, list) or not all(isinstance(r, Mapping) for r in rows):
                raise ApiError("rows must be a list of objects, one per row.", ["rows"], 'Write rows like [{"element": "6001", "parent": "6000"}].')
            header: List[str] = []
            for r in rows:
                header += [str(k) for k in r if str(k) not in header]
            records = [["" if r.get(h) is None else str(r.get(h)) for h in header] for r in rows]
            where = "The rows"
        else:
            header, records = [], []
            for fname, path in self._import_files(file):
                try:
                    table = loading.read_table(path)
                except Exception:  # noqa: BLE001
                    raise DataError(f"File '{fname}' could not be read.", None, "Save it as UTF-8 CSV (or Parquet) with a header row.") from None
                if header and [h.lower() for h in table.header] != [h.lower() for h in header]:
                    raise DataError(f"File '{fname}' has other columns than the first file.", header, "Give every file the same header.")
                header = header or table.header
                records += table.rows
            where = "The file" if isinstance(file, str) else "The files"
        try:
            if ignore_columns is not None and not isinstance(ignore_columns, bool) and \
                    not (isinstance(ignore_columns, list) and all(isinstance(x, str) for x in ignore_columns)):
                raise ApiError(f"ignore_columns must be true or a list of column names, not {ignore_columns!r}.", ["ignore_columns"],
                               'Pass ignore_columns: true to load no attribute columns, or a list such as ["Notes", "Source"].')
            t = dimload.read(header, records, ignore_columns or False)
        except ValueError as exc:
            raise DataError(f"{where} {exc}.", list(dimload.RESERVED), "Give a column 'element' (or 'child'), and optionally 'parent', 'weight' and 'type'; "
                            "other columns are attributes unless ignore_columns leaves them out.") from None
        model = self._model(sandbox)
        name = " ".join(dimension.split())
        dim = next((d for n, d in model.dimensions.items() if normalise(n) == normalise(name) and not d.deleted), None)
        if dim is not None and is_system_name(dim.name):
            raise ApiError(f"Dimension '{dim.name}' is generated; load the dimension it belongs to.", [], "Name a model dimension.")
        existing = None if dim is None else self._dimension_now(dim, sandbox)
        p = dimload.plan(t, dim.name if dim is not None else name, existing, bool(move), bool(delete))
        own = not sandbox
        sid = sandbox or self.create_sandbox(f"load_dimension {name}")["sandbox"]
        self._loading = True
        try:
            i = 0
            while i < len(p.steps):
                tool, args = p.steps[i]
                j = i
                while j < len(p.steps) and p.steps[j][0] == "move_element":
                    j += 1
                if j - i >= LOAD_RUN:  # many moves: one rebuild for them all
                    self._move_many(sid, [a for _, a in p.steps[i:j]])
                    i = j
                    continue
                if tool == "add_elements":
                    j = i
                    while j < len(p.steps) and p.steps[j][0] == "add_elements":
                        j += 1
                if tool == "add_elements" and j - i >= LOAD_RUN:  # many adds (one per parent): one rebuild for them all
                    self._add_many(sid, [a for _, a in p.steps[i:j]])
                    i = j
                    continue
                j = i
                args = dict(args)
                if tool == "move_element":
                    args = {("from_parent" if k == "from" else "to_parent" if k == "to" else k): v for k, v in args.items()}
                getattr(self, tool)(sandbox=sid, **args)
                i += 1
        except NiisaError:
            if own:
                self.discard_sandbox(sid)
            raise
        finally:
            self._loading = False
        result: dict = {"dimension": dim.name if dim is not None else name, "created": dim is None, **p.counts, "steps": len(p.steps)}
        if p.not_applied:
            result["not_applied"] = p.not_applied[:50]
            if len(p.not_applied) > 50:
                result["not_applied_count"] = len(p.not_applied)
        if dry_run:
            self.discard_sandbox(sid)
            result["dry_run"] = True
        elif own:
            result["version"] = self.commit_sandbox(sid)["version"]
        else:
            result["sandbox"] = sid
        if op_id and not dry_run:
            self._direct_ops[_op_key(op_id)] = result
        return result

    def _add_many(self, sandbox: str, steps: List[dict]) -> None:
        """A load's adds (dimload.plan: one step per existing parent, a hierarchy per new top) in one
        rebuild. Each is checked as add_elements checks it, against the dimension as the load
        found it: the plan only adds under elements that were there before the load."""
        sb = self._sandbox(sandbox)
        dim = self._dimension(steps[0]["dimension"], sandbox)
        ops = [self._add_elements_op(dim, a["elements"], a.get("under"), a.get("hierarchy"), a.get("metadata"), None, None, None) for a in steps]
        self._restructure(sb, None, [{k: v for k, v in o.items() if k != "was"} for o in sb.structure] + ops)
        sb.validated = None

    def _move_many(self, sandbox: str, moves: List[dict]) -> None:
        """A load's moves (dimload.plan: from and to, or to only, with a weight), in one rebuild.
        The plan names elements and parents that exist and moves nothing where it already is; as
        move_element would, a move under a committed leaf is refused (it would lose that leaf's
        cells). An element put under itself is refused when the model compiles."""
        sb = self._sandbox(sandbox)
        dim = self._dimension(moves[0]["dimension"], sandbox)
        base_dim = next((d for n, d in self.model.dimensions.items() if normalise(n) == normalise(dim.name)), None)
        committed = {normalise(e.name) for e in base_dim.live()} if base_dim is not None else set()

        def find(name: object, what: str):
            if not isinstance(name, str) or not name.strip() or not dim.has(name):
                names = [e.name for e in dim.live()]
                raise ApiError(f"Dimension '{dim.name}' has no element '{name}' ({what}).", closest(str(name), names) or names[:20],
                               "Name an element of the dimension; search_elements finds one.")
            return dim.resolve(name)

        ops = []
        for m in moves:
            el = find(m["element"], "element")
            frm = find(m["from"], "from") if m.get("from") is not None else None
            to = find(m["to"], "to") if m.get("to") is not None else None
            if to is not None and to.is_leaf and normalise(to.name) in committed:
                raise ApiError(f"'{to.name}' is a leaf; putting something under it would make it a total and lose its cells.",
                               [to.name], "Move it under a total. Turning a leaf into a total comes with element type changes.")
            ops.append({"op": "move_element", "dimension": dim.name, "element": el.name, "from": frm.name if frm else None,
                        "to": to.name if to else None, "weight": m.get("weight"), "before": None})
        self._restructure(sb, None, [{k: v for k, v in o.items() if k != "was"} for o in sb.structure] + ops)
        sb.validated = None

    def _dimension_now(self, dim: Dimension, sandbox: Optional[str]) -> dict:
        """A dimension as dimload.plan reads it: each live element's name, parents with weights,
        type and attribute values (as the sandbox, or the base, sees them)."""
        cube = next((c for c in self._model(sandbox).cubes.values() if c.kind == "attribute" and c.of == dim.name), None)
        values: Dict[int, Dict[str, str]] = {}
        if cube is not None:
            engine = self._engine(sandbox)
            for (eid, aid), v in self._inputs(engine).get(cube.name, {}).items():
                if v is not None:
                    values.setdefault(eid, {})[cube.dims[1].elements[aid].name] = str(v)
        elements = {normalise(e.name): (e.name, [(dim.elements[p].name, str(weight_text(w))) for p, w in e.parents],
                                        None if e.numeric_type is None else str(e.numeric_type), values.get(e.id, {}))
                    for e in dim.live()}
        return {"name": dim.name, "elements": elements, "attributes": list(dim.attribute_defs)}

    def _import_files(self, file) -> List[Tuple[str, Path]]:
        """The data files load_data's `file` names: names in the import folder, files or folders."""
        from . import loading
        folder = loading.import_folder(self.import_dir)
        if folder is None:
            raise ApiError("This server has no import folder, so it cannot load files.", None,
                           "Start the server with NIISA_IMPORT_DIR set to the folder that holds the files.")
        if not folder.is_dir():
            raise ApiError(f"The import folder {folder} does not exist.", None,
                           f"Create {folder} and put the files to load there, then name them in file.")
        names = [file] if isinstance(file, str) else (list(file) if isinstance(file, list) else [])
        if not names or not all(isinstance(n, str) and n for n in names):
            raise ApiError("load_data needs file: a file or folder name in the import folder, or a list of them.",
                           loading.listing(folder) or ["(the import folder is empty)"], "Name files from the import folder.")
        out: List[Tuple[str, Path]] = []
        for name in names:
            available = loading.listing(folder)
            if not loading.safe_name(name):
                raise ApiError(f"'{name}' is not a name inside the import folder.", available or ["(the import folder is empty)"],
                               "Give a file or folder name relative to the import folder, without '..'.")
            path = folder / name
            if not path.exists() or not loading.inside(folder, path):
                raise ApiError(f"There is no '{name}' in the import folder.",
                               closest(name, available) or available[:10] or ["(the import folder is empty)"],
                               f"Put the file in {folder}, or name one of the files listed.")
            if path.is_dir():
                found = loading.files_in(path, name)
                if not found:
                    raise ApiError(f"Folder '{name}' holds no .csv or .parquet files.", available,
                                   "Put the data files in the folder, or name a file.")
                out.extend(found)
            elif path.suffix.lower() not in loading.DATA_SUFFIXES:
                raise ApiError(f"'{name}' is not a .csv or .parquet file.", [n for n in available if not n.endswith("/")],
                               "Save the data as CSV (or Parquet) and name that file.")
            else:
                out.append((name, path))
        return out

    def _clear_slice(self, c: Cube, clear: Mapping[str, str]) -> Dict[int, Dict[int, int]]:
        """load_data's clear: for each dimension named, the leaves under its element."""
        if not isinstance(clear, Mapping):
            raise ApiError("clear must be a slice: {dimension: element}.", [d.name for d in c.dims],
                           'Write clear like {"Version": "Actual", "Year": "2026"}, or {} for the whole cube.')
        return {c.dim_index(d): c.dims[c.dim_index(d)].leaves_under(resolve_seen(c.dims[c.dim_index(d)], e).id) for d, e in clear.items()}

    def _unwritable(self, writes) -> int:
        """How many of a sandbox's written cells this call's caller may not write (security step 2b)."""
        by_cube: Dict[str, List[Coord]] = {}
        for cname, coord in writes:
            by_cube.setdefault(cname, []).append(coord)
        n = 0
        for cname, coords in by_cube.items():
            c = self.model.cubes.get(cname)
            levels = cube_levels(c.dims, c.name) if c is not None else None
            if levels is not None:
                n += sum(1 for k in coords if cell_level(levels, k) < 2)
        return n

    def commit_sandbox(self, sandbox: str, keep_mine: bool = False) -> dict:
        sb = self._sandbox(sandbox)
        self._check_peer_cycles(sb)
        # Security step 2b: every cell written is checked again, against the grants as they are now.
        n = 0 if sb.structure else self._unwritable(sb.writes)
        if n:
            raise ApiError(f"Sandbox '{sandbox}' wrote {n} cells you may no longer write, so it was not committed.", ["discard_sandbox"], "The grants, the rights rules or the cells they read changed since those writes. Discard the sandbox and write again, or ask a model admin.")
        refreshed = None
        if sb.base_version != self.version:
            # 8a.5c: rebase first, as refresh_sandbox does; commit only when no cell or subset both
            # changed and no base input was cleared, else stop with the sandbox refreshed for review.
            refreshed = sb.base_version
            done = self.refresh_sandbox(sandbox)
            met = done["conflicts"] + done.get("inputs_cleared", []) + done.get("writes_dropped", [])
            total = done["conflicts_count"] + done.get("inputs_cleared_count", 0) + len(done.get("writes_dropped", []))
            if total:
                shown = "; ".join(_met_label(m) for m in met[:COMMIT_CONFLICTS_SHOWN])
                more = f" (and {total - min(len(met), COMMIT_CONFLICTS_SHOWN)} more)" if total > COMMIT_CONFLICTS_SHOWN else ""
                raise ApiError(f"Sandbox '{sandbox}' branched at version {refreshed} and the base has since changed what it changes: "
                               f"{shown}{more}. It is now refreshed onto version {self.version}, keeping its own values, "
                               f"but was not committed. Its values would replace: {'; '.join(sb.contested)}.",
                               ["commit_sandbox", "keep_mine", "write_cells", "discard_sandbox"],
                               "Read those cells. To keep the other changes, write their values into this sandbox, or discard it; "
                               "to replace them with this sandbox's values, commit again with keep_mine: true.")
        # Dec 8 (the overwrite warning; the second agent trial: an agent refused over its partner's
        # cells refreshed and committed again, silently replacing the partner's plan).
        if not keep_mine and sb.contested:
            raise ApiError(f"Sandbox '{sandbox}' would replace changes other commits made since it branched ({'; '.join(sb.contested)}), "
                           "so it was not committed.",
                           ["keep_mine", "diff_sandbox", "write_cells", "discard_sandbox"],
                           "Commit with keep_mine: true to replace them with this sandbox's values; or write the other values into it "
                           "(diff_sandbox with cells compares them), or discard it.")
        if sb.validated != len(sb.writes):
            # Validate now rather than make the agent call validate_sandbox first.
            check = self.validate_sandbox(sandbox)
            if not check["valid"]:
                raise ApiError(f"Sandbox '{sandbox}' fails validation, so it was not committed: "
                               + "; ".join(v["problem"] for v in check["violations"][:5]),
                               ["validate_sandbox", "write_cells", "discard_sandbox"],
                               "Fix or rewrite the cells listed (validate_sandbox shows each with a suggestion), then commit again.")
        found = self._rule_warnings(sandbox)
        version = self.version + 1
        changed = 0
        to_base = _Move(self._model(sandbox), self.model)  # cells of elements and cubes the sandbox adds are empty in the base
        # Every old value before any write: where a rule stets (4b.2c), one write (a flag) can
        # change what another cell shows.
        # A cell that is a total in the base held no input there (Dec 5, G3: a total made a leaf, with
        # its value kept as input, read the same before and after, so it was not recorded and a
        # revert could not take it back).
        olds = {key: (self.base.value(*at) if (at := to_base.key(key)) is not None and self.model.cubes[at[0]].is_leaf_coord(at[1]) else None)
                for key in sb.writes}
        self._reshape_history(sb, version)
        self._rename_history(sb.structure)
        for (cname, coord), w in sb.writes.items():
            old = olds[(cname, coord)]
            if old == w.value:
                continue
            if sb.model is None:
                self.base.write(cname, coord, w.value)
            self.history.setdefault((cname, coord), []).append(
                {"version": version, "sandbox": sb.id, "op_id": w.op_id, "old": old, "new": w.value})
            changed += 1
        if sb.model is not None:
            # The rebuild path: the sandbox's model and engine (the base's inputs, as it is current,
            # plus its writes) become the base. Other open sandboxes keep the model they branched from.
            for other in self.sandboxes.values():
                if other is not sb and other.model is None:
                    other.model = self.model
            self.model, self.base, self._shared = sb.model, sb.engine, None
            for d in self.model.dimensions.values():  # a new dimension's subsets, as it compiled them
                self.subsets.setdefault(d.name, dict(d.subsets))
        clean = [{k: v for k, v in op.items() if k != "was"} for op in sb.structure]
        replaced = apply_all(self.document, clean) if self.document is not None else [None] * len(clean)
        for op, was in zip(clean, replaced):
            if op["op"] in SUBSET_OPS:
                was = self._apply_structure(self.subsets, op)
            self.structure_history.append({"version": version, "sandbox": sb.id, **op, "was": was})
        self.version = version
        written: dict = {}
        for cname, coord in sb.writes:
            written.setdefault(cname, []).append(coord)
        self.note_cells_changed(written)
        self.authors[version] = self.author
        if sb.parent.startswith("revert of version "):
            self.reverts[version] = int(sb.parent[len("revert of version "):])
        if sb.parent.startswith("restore of version "):
            self.restores[version] = int(sb.parent[len("restore of version "):])
        for c in {self.model.cube(n) for n, _ in sb.writes}:  # a deleted cube's too (its writes stay with it, hidden)
            if c.kind == "attribute" and not c.deleted:
                c.dims[0].set_aliases(self.base.leaf[c.name])
        for key in sb.spread_here:  # only this sandbox's own spreads, never stale copies of the base's
            self.patterns[key] = {**sb.patterns[key], "version": version}
        del self.sandboxes[sandbox]
        return {"context": self._context(None, None), "committed": sandbox, "version": version, "cells_changed": changed,
                **({"refreshed_from_version": refreshed} if refreshed is not None else {}),
                **({"structure_changes": len(sb.structure)} if sb.structure else {}),
                **({"rule_warnings": found} if found else {}),
                "note": "The sandbox is closed. Other open sandboxes are now behind the base; commit_sandbox refreshes them "
                        "itself unless they changed the same cells."
                        if self.sandboxes else "The sandbox is closed."}

    # ----- 11. discard_sandbox ------------------------------------------------------------
    def _grants_in(self, sb: "_Sandbox", dimension: str) -> List[dict]:
        """A dimension's grants as the sandbox's document has them (security step 1a)."""
        doc = self._sandbox_document(sb)
        d = next((x for x in doc.get("dimensions") or [] if normalise(str(x.get("name"))) == normalise(dimension)), None)
        grants = d.get("grants") if d is not None else None
        return grants if isinstance(grants, list) else []

    def viewer(self, roles: Optional[List[str]], sandbox: Optional[str] = None, admin: bool = False,
               hidden: Optional[List[List[str]]] = None) -> Optional[dict]:
        """rights.rs viewer: what a caller with these roles may see in the base or a sandbox
        (security step 1c). None: nothing hidden."""
        from .grants import viewer
        if roles is None:
            return None
        if sandbox:
            try:
                self._sandbox(sandbox)
            except NiisaError:
                return None  # the call refuses the sandbox itself
        # The base's grants, as they are now, unless the sandbox changes the structure (rights.rs viewer).
        own = sandbox if sandbox and self.sandboxes[sandbox].structure else None
        model, pools, engine = self._model(own), self._subsets(sandbox), self._engine(sandbox)

        def members_for(dim):
            def members_of(name: str) -> List[int]:
                sub = next(x for n, x in pools[dim.name].items() if normalise(n) == normalise(name))
                return members(dim, sub, engine.value)
            return members_of
        return viewer([d for d in model.dimensions.values() if not d.deleted], lambda d: model.grants.get(d.name, []), members_for, roles,
                      self._rights_tables_for, None if admin else self._deciding_for, hidden)

    def _read_only_reason(self, coord, levels) -> str:
        """rights.rs read_only_reason: why the caller may read a cell but not write it, for
        explain_cell (the reason a write there is refused with)."""
        from .grants import why_not_written
        why = why_not_written(levels, coord)
        if why and why[0] == "rule":
            who, text = _rights_rule_text(self.base.model, why[1].source)
            return f"the rights rule of {who} gives \"{RIGHT_NAMES[why[2]]}\" there{text}."
        if why:
            who, text = _rights_rule_text(self.base.model, why[1])
            return f"only model admins and the rule's deciders write the cells the rights rule of {who} reads{text}."
        return "your roles do not give write on it."

    def _unwritable_cell(self, c, coord, levels) -> ApiError:
        """The refusal of a write to a cell the caller may not write: with the rights rule that
        keeps it, when one does (step 4c), else the grants."""
        from .grants import why_not_written
        label = _label(c, coord)
        why = why_not_written(levels, coord)
        if why and why[0] == "rule":
            who, text = _rights_rule_text(self.base.model, why[1].source)
            return ApiError(f"You may not write cell {label}: the rights rule of {who} gives \"{RIGHT_NAMES[why[2]]}\" there{text}.", None,
                            "Leave it out. The right follows the committed cells the rule reads; a model admin or one of its deciders may change them.")
        if why:
            who, text = _rights_rule_text(self.base.model, why[1])
            return ApiError(f"You may not write cell {label}: only model admins and the rule's deciders write the cells the rights rule of {who} reads{text}.", None,
                            "Leave it out, or ask a model admin or one of the rule's deciders to write it.")
        return ApiError(f"You may not write cell {label}.", None, "Your roles do not give write on it. Leave it out, or ask a model admin to change the grants.")

    def _deciding_for(self, role: str) -> dict:
        """security step 4b: the cells the base's rights rules read (their deciding cells), per
        cube, for the rules whose deciders do not include the role: it may read them, never write
        them. Model admins write them all. Each is, per position a reference names, that element
        and everything under it (a total is decided by the cells under it); and where a rule
        calculates such cells, the cells that rule reads, and so on (step 4c)."""
        out: dict = {}
        for r in self.base.model.rights_rules:
            if any(normalise(d) == normalise(role) for d in r.deciders):
                continue
            seen = set()
            todo = [(ref, {}) for ref in r.rule.refs]  # (reference, the elements the cell reading it is limited to)
            while todo:
                ref, outer = todo.pop()
                if ref.cube is None:
                    continue
                fixed = {p: ref.cube.dims[p].descendants(e) for p, e in ref.overrides.items() if p not in ref.lookups}
                shared = [(p, p) for p in range(len(ref.cube.dims)) if p not in ref.overrides] if ref.cube_name is None else ref.shared
                for rp, cp in shared:  # a position the reference shares with the cell reading it (all it leaves, in its own cube)
                    if cp in outer and rp not in fixed and rp not in ref.lookups:
                        fixed[rp] = outer[cp]
                cells = sorted(fixed.items())
                key = normalise(ref.cube.name)
                if not any(x == cells for x, _ in out.setdefault(key, [])):
                    out[key].append((cells, r))
                for i, rule in enumerate(ref.cube.rules):  # the rules that may calculate these cells
                    if (key, i, tuple(cells)) in seen:
                        continue
                    if all(p not in fixed or fixed[p] & frozenset(ids) for p, ids in rule.target_sets.items()):
                        seen.add((key, i, tuple(cells)))
                        todo.extend((x, fixed) for x in rule.refs)
        return out

    def note_cells_changed(self, cells) -> None:
        """Cells of these cubes changed in the base (a commit, a link fill), per cube name, None
        where too many to list: the rights tables reading them are worked out again, only the
        combinations that read them where that can be told (security step 4d)."""
        from collections import deque
        changes = self.__dict__.setdefault("_cube_changes", {})
        logs = self.__dict__.setdefault("_cube_log", {})
        for name, coords in cells.items():
            key = normalise(name)
            changes[key] = changes.get(key, 0) + 1
            if coords is not None and len(coords) > LOG_CELLS:
                coords = None
            logs.setdefault(key, deque(maxlen=LOG_CHANGES)).append((changes[key], coords))

    def _rights_update(self, model, r, old, at):
        """rights.rs rights_update: a rights table's levels after cells of the cubes it reads
        changed, working out again only the leaf combinations that read them, then the totals;
        None where that cannot be told: worked out in full."""
        refs = r.rule.refs
        if any(x.cube is None or x.lookups or x.lookup_nodes or x.reads_text or x.held or x.attr_of or x.leaves or x.cube.rules
               for x in refs):
            return None
        changes, logs = self.__dict__.get("_cube_changes", {}), self.__dict__.get("_cube_log", {})
        cells = []
        for name, was in at:
            now = changes.get(name, 0)
            if now == was:
                continue
            if not any(normalise(x.cube.name) == name for x in refs):
                return None  # an attribute cube, or one read through rules
            log = {n: coords for n, coords in logs.get(name, ())}
            for n in range(was + 1, now + 1):
                if log.get(n) is None:
                    return None
                cells.extend((name, coord) for coord in log[n])
        cube = model.cubes[r.cube]
        dims = [cube.dims[p] for p in r.depends]
        sizes, stride, leaves = old.sizes, _strides(old.sizes), _leaf_lists(dims)
        total = math.prod(sizes)
        todo: set = set()
        for name, key in cells:
            for x in refs:
                if normalise(x.cube.name) != name:
                    continue
                if not all(key[p] in x.cube.dims[p].descendants(e) for p, e in x.overrides.items()):
                    continue  # the reference never reads this cell
                pairs = [(p, p) for p in range(len(x.cube.dims)) if p not in x.overrides] if x.cube_name is None else x.shared
                lists = []
                for j, p in enumerate(r.depends):
                    rp = next((a for a, b in pairs if b == p), None)
                    if rp is None:
                        lists.append(leaves[j])
                    else:
                        e = key[rp]
                        el = dims[j].elements[e] if e < len(dims[j].elements) else None
                        lists.append([e] if el is not None and not el.children and not el.deleted else [])
                todo.update(sum(e * s for e, s in zip(combo, stride)) for combo in itertools.product(*lists))
                if len(todo) > total // 4 + 1:
                    return None
        from .rights_rules import LEVEL_OF_CODE
        levels = bytearray(old.levels)
        coord = [0] * len(cube.dims)
        changed: List[set] = [set() for _ in dims]  # per position, the changed leaves
        for i in todo:
            rest = i
            for j in range(len(sizes) - 1, -1, -1):
                coord[r.depends[j]] = rest % sizes[j]
                changed[j].add(rest % sizes[j])
                rest //= sizes[j]
            code = self.base._eval(r.rule.expr, cube, tuple(coord))
            levels[i] = LEVEL_OF_CODE.get(int(code), 2) if code == int(code) else 2
        leaves_in = [sorted(c) for c in changed]
        above = [sorted(c | {t.id for t in d.elements if t.children and any(e in d.descendants(t.id) for e in c)}) for d, c in zip(dims, changed)]
        _totals_pass_in(dims, stride, leaves_in, above, levels)
        return levels

    @staticmethod
    def _rights_reads(model, r) -> List[str]:
        """The cubes a rights rule's results may depend on: those it reads, those the rules of
        those cubes read, and so on, and every attribute cube (attribute values reach cells by
        lookups and by text read as element names)."""
        seen: set = set()
        todo = [ref.cube for ref in r.rule.refs]
        while todo:
            c = todo.pop()
            if normalise(c.name) in seen:
                continue
            seen.add(normalise(c.name))
            for rule in c.rules:
                todo.extend(ref.cube for ref in rule.refs)
        seen.update(normalise(c.name) for c in model.cubes.values() if c.kind == "attribute")
        return sorted(seen)

    def _rights_tables_for(self, role: str) -> dict:
        """security step 4b: a role's rights rules worked out from the committed base, never a
        sandbox's (data-driven-rights.md), per cube. Each rule's table is kept until cells of a
        cube it may depend on change in the base, or the model changes (step 4d)."""
        from .grants import RightsTable
        from .rights_rules import LEVEL_OF_CODE
        model = self.base.model
        if not model.rights_rules:
            return {}
        cache = getattr(self, "_rights_cache", None)
        if cache is None or cache[0] is not self.base or cache[1] is not model:
            cache = self._rights_cache = (self.base, model, {})
        changes = self.__dict__.setdefault("_cube_changes", {})
        out: dict = {}
        for i, r in enumerate(model.rights_rules):
            if normalise(r.role) != normalise(role):
                continue
            kept = cache[2].get(i)
            table = kept[0] if kept is not None and all(changes.get(n, 0) == at for n, at in kept[1]) else None
            if kept is not None and table is None:
                levels = self._rights_update(model, r, kept[0], kept[1])
                if levels is not None and os.environ.get("NIISA_CHECK_RIGHTS"):
                    cube = model.cubes[r.cube]

                    def level(coord, r=r, cube=cube):
                        code = self.base._eval(r.rule.expr, cube, tuple(coord))
                        return LEVEL_OF_CODE.get(int(code), 2) if code == int(code) else 2
                    if _rights_levels(cube, list(r.depends), kept[0].sizes, level) != levels:
                        raise AssertionError(f"NIISA_CHECK_RIGHTS: rights rule {i}: the partial update differs from the full one")
                if levels is not None:
                    old = kept[0]
                    table = RightsTable(old.slice, old.depends, old.sizes, bytes(levels), r)
                    cache[2][i] = (table, [(n, changes.get(n, 0)) for n, _ in kept[1]])
            if table is None:
                cube = model.cubes[r.cube]
                sizes = [len(cube.dims[p].elements) for p in r.depends]

                def level(coord, r=r, cube=cube):
                    code = self.base._eval(r.rule.expr, cube, tuple(coord))
                    return LEVEL_OF_CODE.get(int(code), 2) if code == int(code) else 2
                levels = _rights_levels(cube, list(r.depends), sizes, level)
                slice_ = [(p, [False] * len(cube.dims[p].elements)) for p in sorted(r.slice)]
                for p, inside in slice_:
                    for e in r.slice[p]:
                        inside[e] = True
                table = RightsTable(slice_, list(r.depends), sizes, bytes(levels), r)
                cache[2][i] = (table, [(n, changes.get(n, 0)) for n in self._rights_reads(model, r)])
            out.setdefault(normalise(r.cube), []).append(table)
        return out

    def maintain_check(self, tool: str, args: Mapping) -> None:
        """rights.rs maintain_check (security step 5b): a caller let in by a right of maintain on a
        dimension changes only the elements its grants let it write there. The names it gives are
        resolved as it sees them, so one it cannot see is refused as unknown."""
        from .grants import element_level, limited_anywhere
        sandbox = args.get("sandbox") if isinstance(args.get("sandbox"), str) else None
        dim = self._dimension(args.get("dimension"), sandbox)
        if tool == "load_dimension":
            if limited_anywhere(dim):
                raise ApiError(f"load_dimension may change any element of '{dim.name}', and your roles do not give write on all of them.", None,
                               "Use add_elements, move_element, rename and delete_element on the elements you may write, or ask a model admin.")
            return
        names = {"add_elements": ["under"], "move_element": ["element", "from", "to"], "rename": ["from"],
                 "delete_element": ["element"], "set_metadata": ["element"]}[tool]
        given = [args[k] for k in names if isinstance(args.get(k), str) and args[k]]
        if tool == "add_elements" and not given and limited_anywhere(dim):
            raise ApiError(f"You may not add elements at the top of '{dim.name}': your roles limit you to some of its elements.", None,
                           "Add them under an element you may write (under), or ask a model admin.")
        for name in given:
            el = resolve_seen(dim, name)
            if element_level(dim, el.id) < 2:
                raise ApiError(f"You may not change element '{el.name}' of '{dim.name}': your roles do not give write on it.", None,
                               "Leave it out, or ask a model admin to change the grants.")

    def check_rights(self, dimension: str, roles: List[str], elements: Optional[List[str]] = None, sandbox: Optional[str] = None) -> dict:
        """Each role's right on a dimension's elements, worked out from its grants (security step
        1b), in the base or a sandbox: for model admins checking grants before and after a
        commit. Per role: whether the dimension limits it, how many elements it may write, read
        or not see, and for the elements named, the right and the grant that decides it."""
        from .grants import RIGHTS, element_rights
        if sandbox:
            self._sandbox(sandbox)
        model, pools = self._model(sandbox), self._subsets(sandbox)
        dim = self._dimension(dimension, sandbox)
        if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r.strip() for r in roles):
            raise ApiError("Name the roles to check, as a list.", ["roles"], 'Write {"roles": ["APAC planners"]}.')
        if len(roles) > 20:
            raise ApiError(f"Check at most 20 roles at a time, not {len(roles)}.", [], "Split the roles over several calls.")
        if elements is not None and (not isinstance(elements, list) or len(elements) > 1000):
            raise ApiError("elements is a list of at most 1000 element names.", ["elements"], 'Write {"elements": ["APAC", "AU01"]}.')
        ids = []
        for name in elements or []:
            ids.append(dim.resolve(str(name)).id)
        grants = model.grants.get(dim.name, [])
        engine = self._engine(sandbox)

        def members_of(name: str) -> List[int]:
            sub = next(x for n, x in pools[dim.name].items() if normalise(n) == normalise(name))
            return members(dim, sub, engine.value)

        out = []
        for role in roles:
            role = " ".join(role.split())
            rights = element_rights(dim, grants, role, members_of)
            entry: dict = {"role": role, "limited": rights is not None}
            if rights is not None:
                live = [r for e, r in enumerate(rights) if not dim.elements[e].deleted]
                entry["counts"] = {name: sum(1 for r in live if r[0] == level) for level, name in reversed(list(enumerate(RIGHTS)))}
                shown = []
                for e in ids:
                    level, i, frm = rights[e]
                    item: dict = {"element": dim.elements[e].name, "right": RIGHTS[level]}
                    if i is not None:
                        g = grants[i]
                        item["grant"] = {k: g[k] for k in ("element", "subset") if k in g} or {"dimension": dim.name}
                        if frm is not None:
                            item["inherited_from"] = dim.elements[frm].name
                    shown.append(item)
                if elements is not None:
                    entry["elements"] = shown
            out.append(entry)
        return {"context": self._context(None, sandbox), "dimension": dim.name, "roles": out,
                "note": "A role with no grant in this dimension is not limited by it."}

    def save_grant(self, dimension: str, role: str, sandbox: Optional[str] = None, element: Optional[str] = None,
                   subset: Optional[str] = None, right: Optional[str] = None, delete: bool = False, op_id: Optional[str] = None,
                   attribute: Optional[str] = None) -> dict:
        """Give a role a right (none, read or write) on an element or a subset of a dimension, or
        take it away (delete: true), in a sandbox (security step 1a). commit_sandbox makes it part
        of the model. Grants hide the elements a caller cannot read from names, search, describe_model, reads and exports, and limit which cells it may read and write."""
        from .grants import ATTRIBUTE_RIGHTS, DIMENSION_RIGHTS, RIGHTS, grant_on, same_target
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        model = self._model(sandbox)
        dim = self._dimension(dimension, sandbox)
        if not isinstance(role, str) or not role.strip():
            raise ApiError("Name the role the grant is for.", ["role"], "Give the name of a role of the server's access store, such as \"APAC planners\".")
        role = " ".join(role.split())
        if (element is not None) + (subset is not None) + (attribute is not None) > 1:
            raise ApiError("Give one of an element, a subset or an attribute; none gives a right on the dimension itself.", ["element", "subset", "attribute"],
                           'Write {"element": "APAC"} for one element and what is under it, {"subset": "Open Months"}, {"attribute": "Salary"}, or none with right none to hide the dimension.')
        if delete and right is not None:
            raise ApiError("Give a right, or delete: true, not both.", ["right", "delete"],
                           "Pass right to give or change the grant, or delete: true alone to take it away.")
        whole = element is None and subset is None and attribute is None  # step 5a: a right on the dimension itself
        if not delete and attribute is not None and right not in ATTRIBUTE_RIGHTS:
            raise ApiError(f"A right on an attribute is none or read, not {right!r}.", list(ATTRIBUTE_RIGHTS),
                           "Give none (the attribute hidden) or read; writing attribute values follows the dimension.")
        if not delete and whole and right not in DIMENSION_RIGHTS:
            raise ApiError(f"A right on the dimension itself is none, read or maintain, not {right!r}.", list(DIMENSION_RIGHTS),
                           "Give none (the dimension and every cube that uses it hidden), read, or maintain (change its elements), or name an element or a subset.")
        if not delete and not whole and attribute is None and right not in RIGHTS:
            raise ApiError(f"right must be one of none, read, write, not {right!r}.", list(RIGHTS), "Give none (hidden), read or write.")
        d = model.dimensions[dim.name]
        if whole:
            target: dict = {}
        elif attribute is not None:
            live = d.live_attributes()
            a = next((x for x in live if normalise(x) == normalise(str(attribute))), None)
            if a is None:
                raise ApiError(f"Dimension '{dim.name}' has no attribute '{attribute}'.", live or ["(no attributes)"], "Name one of its attributes.")
            target = {"attribute": a}
        elif element is not None:
            target = {"element": d.resolve(str(element)).name}
        else:
            given = " ".join(str(subset).split())
            pool = sb.subsets[dim.name]  # the sandbox's subsets, its own saves too
            found = next((x for n, x in pool.items() if normalise(n) == normalise(given)), None)
            names = [x.name for x in pool.values() if getattr(x, "scope", "shared") == "shared"]
            if found is None:
                raise ApiError(f"Dimension '{dim.name}' has no subset '{given}'.", closest(given, names) or names[:10],
                               "Name one of its subsets, or save the subset first.")
            if getattr(found, "scope", "shared") != "shared":
                raise ApiError(f"Subset '{found.name}' of '{dim.name}' is private: a private subset cannot carry rights.", None,
                               "Grant to an element, or to a shared subset.")
            if found.data is not None:
                raise ApiError(f"Subset '{found.name}' of '{dim.name}' has a data stage: a number changing must not change who can see what.", None,
                               "Grant to an element, or to a subset without a data stage.")
            target = {"subset": found.name}
        have = next((g for g in self._grants_in(sb, dim.name) if isinstance(g, dict)
                     and normalise(str(g.get("role"))) == normalise(role) and same_target(g, target)), None)
        if delete and have is None:
            on = lambda g: f"{next(iter(grant_on(g)))} '{next(iter(grant_on(g).values()))}'" if grant_on(g) else "the dimension itself"  # noqa: E731
            mine = [on(g) for g in self._grants_in(sb, dim.name) if isinstance(g, dict) and normalise(str(g.get("role"))) == normalise(role)]
            raise ApiError(f"Role '{role}' has no grant on {on(target)} of '{dim.name}'.", mine or ["(no grants for this role)"],
                           "Name one of its grants listed, or give one with right.")
        if delete:
            op = {"op": "delete_grant", "dimension": dim.name, "role": str(have["role"]), **target}  # type: ignore[index]
        else:
            op = {"op": "save_grant", "dimension": dim.name, "role": role, **target, "right": right}
        self._restructure(sb, op)
        sb.validated = None
        result = {"context": self._context(None, sandbox), "changes": [op],
                  "note": f"{'Removed' if delete else 'Saved'} in sandbox {sandbox}: describe_model with document: true in this sandbox shows "
                          "the dimension's grants; commit_sandbox makes it part of the model. Grants hide the elements a caller cannot read from names, search, describe_model, reads and exports, and limit which cells it may read and write."}
        if op_id:
            sb.ops[op_id] = result
        return result

    def save_rights(self, role: str, cube: str, sandbox: Optional[str] = None, rule: Optional[str] = None, slice: Optional[Mapping] = None,
                    deciders: Optional[Sequence[str]] = None, delete: bool = False, op_id: Optional[str] = None) -> dict:
        """Give a role a rights rule on a cube, or on a slice of it, or take it away (delete: true), in
        a sandbox (security step 4a, docs/data-driven-rights.md). commit_sandbox makes it part of
        the model."""
        from .structure import rights_key
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        if not isinstance(role, str) or not role.strip():
            raise ApiError("Name the role the rights rule is for.", ["role"], "Give the name of a role of the server's access store, such as \"Planners\".")
        role = " ".join(role.split())
        c = self._cube(cube, sandbox)
        if c.kind != "model":
            raise ApiError(f"Cube '{c.name}' is not a model cube: rights rules cover the cells of model cubes.", None, "Name one of the model's own cubes.")
        if delete and rule is not None:
            raise ApiError("Give a rule, or delete: true, not both.", ["rule", "delete"],
                           "Pass rule to give or change the rights rule, or delete: true alone to take it away.")
        if not delete and (not isinstance(rule, str) or not rule.strip()):
            raise ApiError("Give the rights rule.", ["rule"], 'Write the right as a rule, such as "if(Status![Closed] = 1, \\"read\\", \\"write\\")".')
        named: Dict[str, str] = {}
        if slice is not None:
            if not isinstance(slice, Mapping):
                raise ApiError("slice is an object of dimension: element.", ["slice"], 'Write {"Version": "Actual"}.')
            for dname, ename in slice.items():
                pos = next((p for p, d in enumerate(c.dims) if normalise(d.name) == normalise(str(dname))), None)
                if pos is None:
                    raise ApiError(f"Cube '{c.name}' has no dimension '{dname}'.", closest(str(dname), [d.name for d in c.dims]) or [d.name for d in c.dims],
                                   "Name one of the cube's dimensions.")
                named[c.dims[pos].name] = c.dims[pos].resolve(str(ename)).name
        if deciders is not None and (not isinstance(deciders, list) or not all(isinstance(d, str) and d.strip() for d in deciders)):
            raise ApiError("deciders is a list of role names.", ["deciders"], 'Write ["Close managers"].')
        where = {"role": role, "cube": c.name, **({"slice": named} if named else {})}
        have = next((r for r in (self._sandbox_document(sb).get("rights") or []) if rights_key(r) == rights_key(where)), None)
        if delete and have is None:
            mine = [f"cube '{r.get('cube')}'" + (f" ({_slice_text(r['slice'])})" if isinstance(r.get("slice"), dict) and r["slice"] else "")
                    for r in self._sandbox_document(sb).get("rights") or [] if isinstance(r, dict) and normalise(str(r.get("role"))) == normalise(role)]
            raise ApiError(f"Role '{role}' has no rights rule on cube '{c.name}'" + (f" ({_slice_text(named)})" if named else "") + ".",
                           mine or ["(no rights rules for this role)"], "Name one of its rights rules listed, or give one with rule.")
        if delete:
            op = {"op": "delete_rights", "role": str(have["role"]), "cube": c.name, **({"slice": named} if named else {})}  # type: ignore[index]
        else:
            op = {"op": "save_rights", **where, "rule": " ".join(str(rule).split()),
                  **({"deciders": [" ".join(d.split()) for d in deciders]} if deciders else {})}
        self._restructure(sb, op)
        sb.validated = None
        result = {"context": self._context(None, sandbox), "changes": [op],
                  "note": f"{'Removed' if delete else 'Saved'} in sandbox {sandbox}: describe_model in this sandbox lists the rights rules and the "
                          "dimensions each varies over; commit_sandbox makes it part of the model."}
        if op_id:
            sb.ops[op_id] = result
        return result

    def save_subset(self, dimension: str, name: str, sandbox: Optional[str] = None, definition: Optional[Mapping] = None,
                    delete: bool = False, op_id: Optional[str] = None) -> dict:
        """Create, replace or delete a subset in a sandbox (8a.1). The definition is a format 1
        subset object; commit_sandbox makes it part of the model."""
        from .model import SYSTEM_PREFIX, is_system_name
        from .subsets import private_key_ok, standard_specs
        if not sandbox and (delete or (isinstance(definition, Mapping) and definition.get("scope") == "private")):
            return self._save_private(dimension, name, definition, delete, op_id)  # step 5d
        if not sandbox:
            raise StructureError("Structure changes go in a sandbox.", ["sandbox"],
                                 "Call create_sandbox, pass its id as sandbox, review with diff_sandbox, then commit_sandbox.")
        sb = self._sandbox(sandbox)
        if op_id and op_id in sb.ops:
            return {**sb.ops[op_id], "replayed": True}
        dim = self._dimension(dimension, sandbox)
        name = " ".join(str(name).split())
        if not name:
            raise ModelError(f"Dimension '{dim.name}' has a subset with an empty name.", None, "Give every subset a name.")
        private = _PRIVATE_SAVE.get()  # step 5d: _save_private's own key
        if is_system_name(name) and not (private and (delete or private_key_ok(name, definition))):
            raise ModelError(f"Subset '{name}' of '{dim.name}' starts with '{SYSTEM_PREFIX}', which is reserved for the standard subsets.",
                             list(standard_specs(dim)), f"Choose a name that does not start with '{SYSTEM_PREFIX}'; the standard subsets are generated for you.")
        if delete and definition is not None:
            raise ApiError("Give a definition, or delete: true, not both.", ["definition", "delete"],
                           "Pass definition to create or replace the subset, or delete: true alone to delete it.")
        if not delete and definition is None:
            raise ApiError("Give the subset's definition, or delete: true to delete it.", ["definition", "delete"],
                           'Write definition like {"hierarchy": {"below": "Group", "leaves": true}}.')
        pool = sb.subsets[dim.name]
        existing = next((s for k, s in pool.items() if normalise(k) == normalise(name)), None)
        if delete and existing is None:
            find_subset(dim, name, ApiError, pool)
        model = sb.model or self.model
        held = existing.name if existing is not None else name
        roles = [str(g.get("role")) for g in self._grants_in(sb, dim.name) if isinstance(g, dict) and normalise(str(g.get("subset", ""))) == normalise(held)]
        if roles and (delete or (isinstance(definition, Mapping) and "data" in definition)):  # security step 1a
            why = "delete it" if delete else "give it a data stage (a number changing must not change who can see what)"
            raise StructureError(f"Subset '{held}' of '{dim.name}' carries grants (roles {', '.join(roles)}), so you cannot {why}.", roles,
                                 "Remove its grants first: save_grant with the role, the subset and delete: true.")
        if delete:
            op = {"op": "delete_subset", "dimension": dim.name, "subset": existing.name}  # type: ignore[union-attr]
        else:
            define_subset(model, model.dimensions[dim.name], name, definition)  # check it before recording anything
            op = {"op": "save_subset", "dimension": dim.name, "subset": name, "definition": dict(definition)}  # type: ignore[arg-type]
        if self._needs_model([op]) or sb.model is not None:
            self._restructure(sb, op)  # a rule targets it: the rules compile again (and are checked against the inputs)
        else:
            op["was"] = self._apply_structure(sb.subsets, op)
            sb.structure.append(op)
        sb.validated = None
        result = {"context": self._context(None, sandbox), "changes": [op],
                  "note": f"{'Deleted' if delete else 'Saved'} in sandbox {sandbox}: read_slice and describe_model with this "
                          "sandbox see it; commit_sandbox makes it part of the model."}
        if op_id:
            sb.ops[op_id] = result
        return result

    def _save_private(self, dimension: str, name: str, definition: Optional[Mapping], delete: bool, op_id: Optional[str]) -> dict:
        """save_subset of a private subset (security step 5d): straight to the model, no sandbox,
        for any principal with read on it. Its owner is the caller; its name is the caller's own,
        apart from other owners' private subsets, and not that of a shared subset it sees."""
        if op_id and _op_key(op_id) in self._direct_ops:
            return {**self._direct_ops[_op_key(op_id)], "replayed": True}
        dim = self._dimension(dimension)
        name = " ".join(str(name).split())
        if not name:
            raise ModelError(f"Dimension '{dim.name}' has a subset with an empty name.", None, "Give every subset a name.")
        if delete and definition is not None:
            raise ApiError("Give a definition, or delete: true, not both.", ["definition", "delete"],
                           "Pass definition to create or replace the subset, or delete: true alone to delete it.")
        view = self._seen_subsets(None).get(dim.name, {})
        found = next((s for k, s in view.items() if normalise(k) == normalise(name)), None)
        principal = PRINCIPAL.get()
        if delete:
            if found is None:
                find_subset(dim, name, ApiError, view)
            if found.scope != "private" or found.owner is None or (principal is not None and normalise(found.owner) != normalise(principal)):  # type: ignore[union-attr]
                raise StructureError(f"Subset '{name}' of '{dim.name}' is shared: deleting it is a structure change, in a sandbox.", ["sandbox"],
                                     "Call create_sandbox, pass its id as sandbox, then commit_sandbox (model admin).")
            key, spec = found.name, None  # type: ignore[union-attr]
        else:
            owner = principal if principal is not None else definition.get("owner")  # type: ignore[union-attr]
            if not isinstance(owner, str) or not owner:
                raise ApiError("A private subset belongs to a principal, and this call has none.", ["owner"],
                               "Give owner in the definition, or save a shared subset in a sandbox.")
            if found is not None and found.scope != "private":
                raise ModelError(f"Dimension '{dim.name}' has a shared subset '{found.name}'.", None,
                                 "Give your private subset another name.")
            spec = {**definition, "scope": "private", "owner": owner}  # type: ignore[dict-item]
            self._private_names(dim, name, spec)
            key = private_key(owner, name)
        token = _PRIVATE_SAVE.set(True)
        sid = self.create_sandbox(name="private subset")["sandbox"]
        try:
            if delete:
                self.save_subset(dim.name, key, sid, delete=True)
            else:
                self.save_subset(dim.name, key, sid, definition=spec)
                s = self._subsets(sid)[dim.name][next(k for k in self._subsets(sid)[dim.name] if normalise(k) == normalise(key))]
                if subset_hidden(self._model(sid), self._model(sid).dimensions[dim.name], s):
                    raise ApiError(f"The definition of subset '{name}' reads cells you cannot read.", None,
                                   "Read a cube and cells your roles give read on.")
            done = self.commit_sandbox(sid)
        except NiisaError:
            self.sandboxes.pop(sid, None)
            raise
        finally:
            _PRIVATE_SAVE.reset(token)
        op = {"op": "delete_subset" if delete else "save_subset", "dimension": dim.name, "subset": name,
              **({"definition": dict(definition)} if not delete else {}), "scope": "private"}  # type: ignore[arg-type]
        result = {"context": self._context(None, None), "changes": [op], "committed_version": done["version"],
                  "note": f"{'Deleted' if delete else 'Saved'} your private subset: only you see it."}
        if op_id:
            self._direct_ops[_op_key(op_id)] = result
        return result

    def _private_names(self, dim, name: str, spec: Mapping) -> None:
        """The names a private subset's definition gives, checked as the caller sees the model
        (step 5d): an element, attribute or cube it may not see is unknown, as a misspelling."""
        model = self.model
        h = spec.get("hierarchy")
        if isinstance(h, Mapping):
            for k in ("below", "above"):
                if k in h:
                    resolve_seen(dim, str(h[k]))
        p = spec.get("picklist")
        if isinstance(p, Mapping) and isinstance(p.get("elements"), list):
            for e in p["elements"]:
                resolve_seen(dim, str(e))
        attrs = [a for a in dim.live_attributes() if not hides_attribute(dim.name, a)]
        named: List[object] = []
        t, w, o = spec.get("text"), spec.get("where"), spec.get("sort")
        if isinstance(t, Mapping) and "on" in t and normalise(str(t["on"])) != "name":
            named.append(t["on"])
        if isinstance(w, Mapping):
            named += list(w)
        if isinstance(o, Mapping) and o.get("attribute") is not None:
            named.append(o["attribute"])
        for a in named:
            if not any(normalise(str(a)) == normalise(x) for x in attrs):
                raise ModelError(f"Dimension '{dim.name}' has no attribute '{a}'.", attrs or ["(no attributes)"], "Use one of its attributes (listed).")
        seen = [c for c in model.cubes.values() if c.kind in ("model", "link") and not c.deleted and not hides_cube(c) and reads_cube(c)]
        for stage in (spec.get("data"), o):
            if not isinstance(stage, Mapping) or "cube" not in stage:
                continue
            c = next((x for x in seen if normalise(x.name) == normalise(str(stage["cube"]))), None)
            if c is None:
                raise ModelError(f"There is no cube '{stage['cube']}'.", [x.name for x in seen], "Use one of the model's cubes.")
            cell = stage.get("cell")
            for dname, ename in (cell.items() if isinstance(cell, Mapping) else ()):
                d = next((x for x in c.dims if normalise(x.name) == normalise(str(dname))), None)
                if d is not None and not hides_dimension(d.name):
                    resolve_seen(d, str(ename))

    def _restructure(self, sb: _Sandbox, op: Optional[dict], ops: Optional[List[dict]] = None, force_model: bool = False) -> List[CellKey]:
        """Add an operation to a sandbox (or give it `ops` instead) through the rebuild path, over
        its inputs as they are (the base it branched from, plus its writes). Nothing changes if it
        fails. Returns the writes dropped: those whose element or cube the operations no longer add.
        Names the operations make are checked against the naming rules (names already in the
        model are left alone)."""
        if ops is None and op is not None and not op.get("retired"):
            for retire in self._retirements(sb, op):
                self._restructure(sb, retire)
        if ops is None:
            ops = [{k: v for k, v in o.items() if k != "was"} for o in sb.structure] + [op]  # type: ignore[list-item]
        rebuilt = _Sandbox(sb.id, sb.name, sb.parent, sb.base_version, sb.engine)
        rebuilt.model = sb.model
        before = self._model(sb.id)
        writes, dropped, move = self._replay(rebuilt, ops, sb.writes, before, engine=sb.engine, force_model=force_model)
        if rebuilt.model is not None:  # None: the operations left the model as the base has it (subsets only)
            check_new_names(before, rebuilt.model)
        sb.subsets, sb.structure, sb.model, sb.engine = rebuilt.subsets, rebuilt.structure, rebuilt.model, rebuilt.engine
        sb.summed = rebuilt.summed
        sb.writes = writes
        self._move_spreads(sb, move, {k: v for k, v in sb.patterns.items() if k not in sb.spread_here})
        if op is not None:
            op["was"] = sb.structure[-1]["was"]
        return dropped

    def _retirements(self, sb: _Sandbox, op: dict) -> List[dict]:
        """Renames that move deleted objects out of the names `op` brings in (Dec 5, docs/cube-
        restructure.md B2): a deleted cube, dimension, attribute or element keeps its id, cells and
        history, but gives up its name, taking a free one such as 'Orders (deleted)'. Before, its
        name stayed taken: a new 'Orders' was refused while reads said there was no 'Orders'."""
        model = self._model(sb.id)
        out = []
        for kind, dname, name in new_names(op):
            key = normalise(name)
            if kind == "cube":
                held = [c.name for c in model.cubes.values() if c.kind != "attribute"]
                hit = next((c.name for c in model.cubes.values() if c.deleted and normalise(c.name) == key), None)
            elif kind == "dimension":
                held = list(model.dimensions)
                hit = next((d.name for d in model.dimensions.values() if d.deleted and normalise(d.name) == key), None)
            else:
                dim = next((d for d in model.dimensions.values() if normalise(d.name) == normalise(dname)), None)
                if dim is None:
                    continue
                if kind == "attribute":
                    held = list(dim.attribute_defs)
                    hit = next((a for a in dim.attribute_defs if normalise(a) == key and key in dim.attr_deleted), None)
                else:
                    held = [e.name for e in dim.elements]
                    hit = next((e.name for e in dim.elements if e.deleted and normalise(e.name) == key), None)
            if hit is None:
                continue
            taken = {normalise(n) for n in held}
            n = 1
            while True:
                tail = " (deleted)" if n == 1 else f" (deleted {n})"
                retired = hit[:NAME_LIMIT - len(tail)] + tail
                if normalise(retired) not in taken:
                    break
                n += 1
            out.append({"op": "rename", "kind": kind, **({"dimension": dname} if kind in ("element", "attribute") else {}),
                        "from": hit, "to": retired, "retired": True})
        return out

    def _structure_args(self, sandbox: Optional[str], op_id: Optional[str]) -> Tuple[_Sandbox, Optional[dict]]:
        if not sandbox:
            raise StructureError("Structure changes go in a sandbox.", ["sandbox"],
                                 "Call create_sandbox, pass its id as sandbox, review with diff_sandbox, then commit_sandbox.")
        sb = self._sandbox(sandbox)
        if op_id and op_id in sb.ops:
            return sb, {**sb.ops[op_id], "replayed": True}
        return sb, None

    def _check_peer_cycles(self, sb: "_Sandbox") -> None:
        """Before a commit that changes structure, on a server holding other models (peers, set
        by the server for the call: [(name, model or None for this one)], in its order, with their
        rule graphs): refused when rules of different models would read each other through links
        in a circle (rules.py check_models_cycles). load_dimension and batch commit through here."""
        peers = getattr(self, "peers", None)
        if not peers or not sb.structure or self.document is None:
            return
        from .rules import check_models_cycles
        try:
            mine = Model.from_dict(self._sandbox_document(sb))
        except NiisaError:
            return  # the commit itself explains
        models = {n: (m if m is not None else mine) for n, m in peers}
        check_models_cycles(models, dict(getattr(self, "peer_graphs", None) or {}))

    def _sandbox_document(self, sb: _Sandbox) -> dict:
        if self.document is None:
            raise self._no_document()
        return document_with(self.document, sb.structure)

    def save_rule(self, cube: str, sandbox: Optional[str] = None, rule: object = None, before: Optional[str] = None,
                  delete: bool = False, name: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Add, replace, move or delete a rule of a cube, in a sandbox (8a.3). A rule is named in
        its text (rule <name> for ...): saving a rule with an existing name replaces it in place,
        or before the rule `before` names; a new rule goes last, or before `before`."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        c = self._cube(cube, sandbox)
        if c.kind == "attribute":
            raise ApiError(f"Cube '{c.name}' holds attribute values and has no rules.",
                           [n for n, x in self._model(sandbox).cubes.items() if x.kind != "attribute" and not x.deleted], "Save rules on one of the model's cubes.")
        rules = next(x for x in self._sandbox_document(sb)["cubes"] if normalise(x["name"]) == normalise(c.name)).get("rules") or []
        names = [rule_name(r) or "" for r in rules]
        if delete and rule is not None:
            raise ApiError("Give a rule, or delete: true with the rule's name, not both.", ["rule", "delete"],
                           "Pass rule to add or replace a rule, or name and delete: true to delete one.")
        if delete:
            at = next((n for n in names if normalise(n) == normalise(str(name))), None) if name is not None else None
            if at is None:
                raise ApiError(f"Cube '{c.name}' has no rule '{name}'.", names or ["(no rules)"],
                               "Name one of the cube's rules; describe_model lists them.")
            op = {"op": "delete_rule", "cube": c.name, "rule": at}
        else:
            if rule is None:
                raise ApiError("Give the rule, or delete: true with the rule's name to delete one.", ["rule", "delete"],
                               'Write rule like "rule margin for all: [Margin] = [Revenue] - [Costs]".')
            definition = _rule_definition(rule)
            given = rule_name(definition)
            if name is not None and (given is None or normalise(str(name)) != normalise(given)):
                raise ApiError(f"The rule is named '{given}' in its text, not '{name}'." if given else
                               f"The rule's text does not start with rule {name} for ...", [given] if given else ["rule"],
                               "Leave name out when saving a rule; a rule is named in its text: rule <name> for leaves|totals|all: ...")
            current = next((n for n in names if given is not None and normalise(n) == normalise(given)), None)
            if before is not None:
                target = next((n for n in names if normalise(n) == normalise(str(before))), None)
                if target is None or (given is not None and normalise(target) == normalise(given)):
                    raise ApiError(f"Cube '{c.name}' has no other rule '{before}' to put this rule before.",
                                   [n for n in names if given is None or normalise(n) != normalise(given)] or ["(no other rules)"],
                                   "Name another of the cube's rules, or leave before out: a replaced rule keeps its place and a new one goes last.")
                before = target
            op = {"op": "save_rule", "cube": c.name, "rule": current or given or "", "definition": definition, "before": before}
        self._restructure(sb, op)
        sb.validated = None
        verb = "Deleted" if delete else "Saved"
        result = {"context": self._context(c, sandbox), "changes": [op],
                  "note": f"{verb} in sandbox {sandbox}: read_slice, explain_cell and writes in this sandbox use it; "
                          "commit_sandbox makes it part of the model."}
        if op_id:
            sb.ops[op_id] = result
        return result

    def set_metadata(self, sandbox: Optional[str] = None, dimension: Optional[str] = None, element: Optional[str] = None,
                     cube: Optional[str] = None, description: Optional[str] = None, unit: Optional[str] = None, attribute: Optional[str] = None,
                     aliases: Optional[Sequence[str]] = None, settings: Optional[Mapping] = None, op_id: Optional[str] = None,
                     default: Optional[str] = None, display_alias: Optional[str] = None, type: Optional[str] = None,
                     default_type: Optional[str] = None, round: Optional[bool] = None, clear: Optional[bool] = None,
                     type_dimensions: Optional[Sequence[str]] = None, closed_through: Optional[str] = None,
                     format: Optional[str] = None, default_format: Optional[str] = None) -> dict:
        """Change labels and settings, in a sandbox (8a.3): the model's description and settings, a
        dimension's or cube's description, a dimension's default element and display alias (8b),
        an element's description and unit, and aliases to add. 8b.2: an element's type and a
        cube's default type, the stored values kept; round: true rounds those with more decimals
        than a narrower type allows (else refused)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        model = self._model(sandbox)
        if element is not None and dimension is None:
            raise ApiError("An element is named with its dimension.", ["dimension"],
                           'Pass dimension as well, for example {"dimension": "Account", "element": "Revenue"}.')
        if cube is not None and dimension is not None:
            raise ApiError("Give a dimension (and element) or a cube, not both.", ["dimension", "cube"], "Set one thing's labels per call.")
        if attribute is not None and dimension is None:
            raise ApiError("An attribute is named with its dimension.", ["dimension"],
                           'Pass dimension as well, for example {"dimension": "Entity", "attribute": "Region"}.')
        if attribute is not None and element is not None:
            raise ApiError("Give an element or an attribute, not both.", ["element", "attribute"], "Set one thing's labels per call.")
        target: dict = {}
        if dimension is not None:
            dim = self._dimension(dimension, sandbox)
            target["dimension"] = dim.name
            if element is not None:
                target["element"] = model.dimensions[dim.name].resolve(str(element)).name
            if attribute is not None:
                live = model.dimensions[dim.name].live_attributes()
                hit = next((n for n in live if normalise(n) == normalise(str(attribute))), None)
                if hit is None:
                    raise ApiError(f"Dimension '{dim.name}' has no attribute '{attribute}'.", live or ["(no attributes)"],
                                   "Name one of its attributes, or declare one with add_attribute.")
                target["attribute"] = hit
        elif cube is not None:
            target["cube"] = self._cube(cube, sandbox).name
        kind = target_kind(target)
        given = {k: v for k, v in (("description", description), ("unit", unit), ("aliases", aliases), ("settings", settings),
                                   ("default", default), ("display_alias", display_alias), ("closed_through", closed_through), ("type", type),
                                   ("format", format), ("default_type", default_type), ("default_format", default_format),
                                   ("type_dimensions", type_dimensions)) if v is not None}
        if round is not None and not isinstance(round, bool):
            raise ApiError(f"round must be true or false, not {round!r}.", ["round"], "Pass round: true to round values to a narrower type.")
        if round and not any(k in given for k in ("type", "default_type", "type_dimensions")):
            raise ApiError("round goes with a type change.", ["type", "default_type", "type_dimensions"],
                           "Pass round with type (an element), or default_type or type_dimensions (a cube).")
        if clear is not None and not isinstance(clear, bool):
            raise ApiError(f"clear must be true or false, not {clear!r}.", ["clear"], "Pass clear: true to clear text that is not a number.")
        if clear and not any(k in given for k in ("type", "type_dimensions")):
            raise ApiError("clear goes with a type change.", ["type", "type_dimensions"],
                           "Pass clear with type (an element) or type_dimensions (a cube), when text becomes a number.")
        valid = list(METADATA_FIELDS[kind])
        if not given:
            raise ApiError(f"Give something to set on the {kind}.", valid, f"On the {kind}, set {', '.join(valid)}.")
        for key in given:
            if key not in valid:
                raise ApiError(f"{key} cannot be set on the {kind}.", valid, f"On the {kind}, set {', '.join(valid)}.")
        for key in ("description", "unit", "default", "display_alias", "closed_through", "type", "format", "default_type", "default_format"):
            if key in given and not isinstance(given[key], str):
                raise ApiError(f"{key} must be text, not {given[key]!r}.", [key], f'Write {key} as a string; "" clears it.')
        doc = self._sandbox_document(sb)
        holder = doc
        if kind == "cube":
            holder = next(x for x in doc["cubes"] if normalise(x["name"]) == normalise(target["cube"]))
        elif kind in ("dimension", "element"):
            holder = next(x for x in doc["dimensions"] if normalise(x["name"]) == normalise(target["dimension"]))
            if kind == "element":
                elements = holder.get("elements")
                found = None
                if isinstance(elements, dict):
                    found = next((m for n, m in elements.items() if normalise(n) == normalise(target["element"])), None)
                holder = found or {}
        elif kind == "attribute":
            dim_doc = next(x for x in doc["dimensions"] if normalise(x["name"]) == normalise(target["dimension"]))
            holder = next((v for n, v in (dim_doc.get("attributes") or {}).items() if normalise(n) == normalise(target["attribute"])), None) or {}
        change: dict = {}
        for key, value in given.items():
            if key in ("description", "unit"):
                change[key] = value if value != "" else None
            elif key in ("default", "closed_through"):
                dim = model.dimensions[target["dimension"]]
                change[key] = dim.resolve(value).name if value != "" else None
            elif key == "display_alias":
                dim = model.dimensions[target["dimension"]]
                names = [n for n, (k, _) in dim.attribute_defs.items() if k == "alias" and normalise(n) not in dim.attr_deleted]
                hit = next((n for n in names if normalise(n) == normalise(value)), None)
                if value != "" and hit is None:
                    raise ApiError(f"Dimension '{dim.name}' has no alias attribute '{value}'.", names or ["(no alias attributes)"],
                                   "Name one of its alias attributes, or declare one with add_attribute kind alias.")
                change[key] = hit
            elif key in ("type", "default_type"):
                change[key] = self._new_type(model, target, key, value)
            elif key in ("format", "default_format"):
                change[key] = self._new_format(model, target, value)
            elif key == "type_dimensions":
                change[key] = self._new_type_dimensions(model, target, value)
            elif key == "aliases":
                if isinstance(value, str) or not isinstance(value, (list, tuple)) or not all(isinstance(a, str) for a in value):
                    raise ApiError(f"aliases must be a list of names to add, not {value!r}.", ["aliases"], 'Write aliases like ["Rev", "4000"].')
                have = list(holder.get("aliases") or [])
                change["aliases"] = have + [a for i, a in enumerate(value) if normalise(a) not in {normalise(x) for x in have + list(value[:i])}]
            else:
                if not isinstance(value, Mapping):
                    raise ApiError(f"settings must be an object of setting to value, not {value!r}.", ["settings"],
                                   'Write settings like {"max_new_spread_cells": 5000}.')
                change["settings"] = {**(holder.get("settings") or {}), **value}
        op = {"op": "set_metadata", "target": target, "set": change}
        if round:
            op["round"] = True
        if clear:
            op["clear"] = True
        self._restructure(sb, op)
        sb.validated = None
        result = {"context": self._context(None, sandbox), "changes": [op],
                  "note": f"Set in sandbox {sandbox}: describe_model and reads in this sandbox show it; commit_sandbox makes it part of the model."}
        warning = self._untyped_warning(self._model(sandbox), op)
        if warning:
            result["warnings"] = [warning]
        if op_id:
            sb.ops[op_id] = result
        return result

    RESTRUCTURE_KINDS = ["add", "remove", "replace", "order"]

    def restructure_cube(self, cube: Optional[str], steps: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Change a cube's dimensions, in a sandbox (docs/cube-restructure.md). Built so far: order,
        the order people and agents see the dimensions in (metadata: cells, rules and calls name
        dimensions, not positions); and add (Dec 6), a dimension whose one element takes the
        cube's cells, with other cubes' rules reading the cube pinned to read what they read."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        if cube is None:
            raise ApiError("Name the cube to restructure.", ["cube"],
                           'Pass cube, for example {"cube": "Sales", "steps": [{"order": ["Version", "Month", "Product"]}]}.')
        c = self._cube(cube, sandbox)
        if c.kind != "model":
            raise ApiError(f"Cube '{c.name}' is {'an' if c.kind == 'attribute' else 'a'} {c.kind} cube, which niisa builds; "
                           "only a model's own cubes can be restructured.", [], "Restructure a cube the model declares.")
        if isinstance(steps, (str, bytes)) or not isinstance(steps, (list, tuple)) or not steps or not all(isinstance(s, Mapping) for s in steps):
            raise ApiError(f"steps must be a list of steps, not {steps!r}.", ["order"],
                           'Write steps like [{"order": ["Version", "Month", "Product"]}].')
        own = [d.name for d in c.dims]
        shown = [d.name for d in c.shown_dims()]
        ops: List[dict] = []
        notes: List[str] = []
        added: List[dict] = []
        removed: List[dict] = []
        settled = list(shown)  # the order as the operations so far leave it

        def settle() -> None:  # the order steps since the last add, as one set_metadata
            if shown != settled:
                ops.append({"op": "set_metadata", "target": {"cube": c.name}, "set": {"order": None if shown == own else list(shown)}})
                settled[:] = shown

        for step in steps:
            kinds = [k for k in self.RESTRUCTURE_KINDS if k in step]
            if len(kinds) != 1:
                raise ApiError(f"Each step is one of add, remove, replace or order: {dict(step)!r}.", self.RESTRUCTURE_KINDS,
                               'Write a step like {"order": ["Version", "Month", "Product"]}.')
            if kinds[0] == "add":
                settle()
                op, note, info = self._restructure_add(c, own, shown, step, sandbox)
                own = own + [op["dimension"]]
                shown = list(op["order"]) if op.get("order") is not None else shown + [op["dimension"]]
                settled[:] = shown
                ops.append(op)
                notes.append(note)
                added.append(info)
                continue
            if kinds[0] == "remove":
                if added or removed or [d.name for d in c.dims] != own:
                    raise ApiError("A remove step goes in a call of its own for now, after any add or other remove has been made "
                                   "with restructure_cube.", ["remove"], "Call restructure_cube again for the remove.")
                settle()
                op, note, info = self._restructure_remove(c, step, sandbox)
                own = [n for n in own if normalise(n) != normalise(op["dimension"])]
                shown = [n for n in shown if normalise(n) != normalise(op["dimension"])]
                settled[:] = shown
                ops.append(op)
                notes.append(note)
                removed.append(info)
                continue
            if kinds[0] != "order":
                raise ApiError(f"{kinds[0]} is not built yet; restructure_cube takes add, remove (keep a leaf, or sum) and order steps so far.",
                               ["add", "remove", "order"],
                               "Add a dimension with add, take one out with remove, reorder with order. To change the dimensions "
                               "otherwise for now: add_cube, export, then load_data.")
            shown = self._restructure_order(c.name, own, step["order"])
        settle()
        if not ops:
            return {"context": self._context(None, sandbox), "changes": [], "order": shown,
                    "note": f"Cube '{c.name}' shows its dimensions in that order already; nothing changed."}
        if not added and not removed:  # order only: a label change
            op = ops[0]
            self._restructure(sb, op)
            sb.validated = None
            result = {"context": self._context(None, sandbox), "changes": [op], "order": shown,
                      "note": f"In sandbox {sandbox}, cube '{c.name}' shows its dimensions in this order: describe_model, export and the "
                              "Explorer follow it. Cells, rules and calls name dimensions, not positions, so none changes. "
                              "commit_sandbox makes it part of the model."}
            if op_id:
                sb.ops[op_id] = result
            return result
        before = document_with(self.document, list(sb.structure)) if self.document is not None else None
        self._restructure(sb, None, ops=[{k: v for k, v in o.items() if k != "was"} for o in sb.structure] + ops)
        for op, done in zip(ops, sb.structure[-len(ops):]):
            op["was"] = done["was"]
        sb.validated = None
        result: dict = {"context": self._context(None, sandbox), "changes": ops, "order": shown}
        model = self._model(sandbox)
        nc = model.cube(c.name)
        if added:
            result["dimensions_added"] = added
        if removed:
            result["dimensions_removed"] = removed
        if before is not None:
            from .structure import rule_name as _rn, rule_text as _rt
            after = document_with(self.document, list(sb.structure))
            rewritten = [{"cube": ca["name"], "rule": _rn(ra), "was": _rt(rb), "now": _rt(ra)}
                         for cb, ca in zip(before.get("cubes") or [], after.get("cubes") or [])
                         for rb, ra in zip(cb.get("rules") or [], ca.get("rules") or []) if _rt(rb) != _rt(ra)]
            if rewritten:
                result["rules_rewritten"] = rewritten
        if nc.rules_text and added:
            from .structure import rule_name as _rn2
            result["rules_area_grown"] = [{"rule": _rn2(t) or str(i + 1), "now_covers": [x["dimension"] for x in added]}
                                          for i, t in enumerate(nc.rules_text)]
        others = [{"sandbox": o.id, "writes": n} for o in self.sandboxes.values() if o is not sb
                  for n in [sum(1 for (cn, _) in o.writes if normalise(cn) == normalise(c.name))] if n]
        if others:
            result["other_sandboxes"] = others
            notes.append("Other open sandboxes write to this cube: once this commits, their writes go to the same element "
                         "when they refresh or commit." if not removed else
                         "Other open sandboxes write to this cube: once this commits, their writes on the kept element move with it "
                         "when they refresh or commit, and their writes on the others are dropped and listed (writes_dropped).")
        result["note"] = " ".join(notes + [f"In sandbox {sandbox}, cube '{c.name}' shows its dimensions as {', '.join(shown)}.",
                                           "commit_sandbox makes it part of the model; undo_structure takes it back."])
        if op_id:
            sb.ops[op_id] = result
        return result

    def _restructure_add(self, c: Cube, own: List[str], shown: List[str], step: Mapping, sandbox: Optional[str]) -> Tuple[dict, str, dict]:
        """An add step: the operation, the sentence the answer says about it, and what it chose.
        The cells go to `at`, else to where a read that leaves the dimension out looks (its
        default, else the top of its first hierarchy, else its one root): the first leaf under it
        whose weight on the way is 1, so its totals show them. A flat dimension with no default
        takes its first element, which becomes its default. Other cubes' rules reading the cube
        pin the dimension at that element, or at `at` when it does not hold `at` at weight 1."""
        from .model import default_name, is_system_name
        extra = [k for k in step if k not in ("add", "at", "position")]
        if extra:
            raise ApiError(f"An add step takes add, at and position, not {', '.join(extra)}.", ["add", "at", "position"],
                           'Write an add step like {"add": "Currency", "at": "AUD"}.')
        name = step["add"]
        if not isinstance(name, str) or not name.strip():
            raise ApiError(f"add names a dimension, not {name!r}.", ["add"], 'Write an add step like {"add": "Currency"}.')
        dim = self._dimension(name, sandbox)
        if is_system_name(dim.name):
            raise ApiError(f"'{dim.name}' is an attribute dimension, which niisa builds; it cannot be added to a cube.", [],
                           "Add a dimension of the model.")
        if any(normalise(n) == normalise(dim.name) for n in own):
            raise ApiError(f"Cube '{c.name}' has '{dim.name}' already.", own, "Add a dimension the cube does not have.")
        position = step.get("position")
        if position is not None and (isinstance(position, bool) or not isinstance(position, int) or not 1 <= position <= len(shown) + 1):
            raise ApiError(f"position must be a whole number from 1 to {len(shown) + 1}, not {position!r}.", ["position"],
                           f"Leave it out to show '{dim.name}' last.")
        read = default_name(dim)
        weights = dim.leaves_under(dim.id_of(read)) if read is not None else {}  # type: ignore[arg-type]
        record = False
        at = step.get("at")
        if at is not None:
            if not isinstance(at, str) or dim.id_of(at) is None or dim.elements[dim.id_of(at)].deleted:  # type: ignore[index]
                raise ApiError(f"'{at}' is not an element of '{dim.name}'.", [e.name for e in dim.live()][:20],
                               "Give at as a leaf of the dimension.")
            e = dim.elements[dim.id_of(at)]  # type: ignore[index]
            if e.children:
                raise ApiError(f"'{e.name}' is a total of '{dim.name}': the cells need a leaf.", [dim.elements[x].name for x in dim.leaves_under(e.id)][:20],
                               "Give at as a leaf, such as one of these.")
            at_name, why = e.name, "as given"
        elif read is not None:
            leaf = next((x for x, w in weights.items() if w == 1), None)
            if leaf is None:
                raise ApiError(f"No leaf under '{read}', the element a read without '{dim.name}' looks at, adds into it at weight 1.",
                               [e.name for e in dim.live() if not e.children][:20], "Give at, the leaf the cells go to.")
            at_name = dim.elements[leaf].name
            why = (f"the first leaf under '{read}', what a read without '{dim.name}' looks at" if dim.elements[leaf].name != read
                   else f"what a read without '{dim.name}' looks at")
        else:
            if not dim.live():
                raise ApiError(f"'{dim.name}' has no elements to put the cells on.", [], "Add elements to it first (add_elements).")
            first = dim.live()[0]
            if first.children:  # several roots and no default: the first root's first leaf, as for a hierarchy
                leaf = next((x for x, w in dim.leaves_under(first.id).items() if w == 1), None)
                if leaf is None:
                    raise ApiError(f"'{dim.name}' has no default and no leaf to choose.", [], "Give at, the leaf the cells go to.")
                first = dim.elements[leaf]
            at_name, record = first.name, dim.default is None and not any(e.children for e in dim.live())
            why = f"the first element of '{dim.name}'" + (", now its default, so reads without it find the cells" if record else "")
        held = read is not None and weights.get(dim.id_of(at_name)) == 1  # type: ignore[arg-type]
        pin = read if held else at_name
        order = None
        if position is not None and position != len(shown) + 1:
            names = shown[:position - 1] + [dim.name] + shown[position - 1:]
            order = None if names == own + [dim.name] else names
        op = {"op": "add_cube_dimension", "cube": c.name, "dimension": dim.name, "at": at_name, "pin": pin,
              "order": order, "default": record}
        note = (f"The cells of '{c.name}' go to '{at_name}' of '{dim.name}' ({why}); give at to choose another leaf."
                if at is None else f"The cells of '{c.name}' go to '{at_name}' of '{dim.name}'.")
        if at is not None and read is not None and not held:
            note += f" Reads that leave '{dim.name}' out look at '{read}', which does not hold '{at_name}' at weight 1, so they will not see these cells."
        info = {"dimension": dim.name, "at": at_name, "chosen": why, "rules_read_it_at": pin, **({"default_recorded": at_name} if record else {})}
        return op, note, info

    def _restructure_remove(self, c: Cube, step: Mapping, sandbox: Optional[str]) -> Tuple[dict, str, dict]:
        """A remove step with keep (Dec 7, docs/cube-restructure.md): the cube keeps the cells on one
        leaf of the dimension and drops the rest (counted; a revert or restore brings them back).
        Rules follow: an item naming the kept leaf is taken out of references to the cube; any
        other use of the dimension refuses the step, listed (rules that calculate or read other
        elements, conditions on it, parent, prev, next, lastleaf and lookups along it, other
        cubes' rules that follow it). Dec 8: keep sum (or keep left out): each remaining cell the
        total over the dimension, into the element a read without it looks at (sum_over); the
        sandbox works the sums out from the base each time it is built (_sum_removed)."""
        from .renames import unpin_rule
        extra = [k for k in step if k not in ("remove", "keep", "round")]
        if extra:
            raise ApiError(f"A remove step takes remove, keep and round, not {', '.join(extra)}.", ["remove", "keep", "round"],
                           'Write a remove step like {"remove": "Scenario", "keep": "Base"}, or {"remove": "Channel", "keep": "sum"}.')
        name = step["remove"]
        own = [d.name for d in c.dims]
        if not isinstance(name, str) or normalise(name) not in c.dim_pos:
            raise ApiError(f"Cube '{c.name}' has no dimension {name!r} to remove.", own, "Name one of the cube's dimensions.")
        p = c.dim_pos[normalise(name)]
        dim = c.dims[p]
        if len(c.dims) == 1:
            raise ApiError(f"'{dim.name}' is the only dimension of cube '{c.name}'; a cube keeps at least one.", [],
                           "Add the dimension the cube should have first, or delete the cube (delete_cube).")
        keep = step.get("keep")
        leaves = [e.name for e in dim.live() if not e.children]
        summing = keep is None or (isinstance(keep, str) and normalise(keep) == "sum")
        rounding = step.get("round", False)
        if not isinstance(rounding, bool):
            raise ApiError(f"round is true or false, not {rounding!r}.", ["true", "false"], "Pass round: true to round sums to the cells' decimals.")
        if rounding and not summing:
            raise ApiError("round goes with keep: sum (a kept leaf's cells keep their values).", ["sum"], "Leave round out, or pass keep: sum.")
        if summing:
            # Dec 8: the total a read that leaves the dimension out looks at, so readers see the same
            read = default_name(dim)
            eid = dim.id_of(read) if read is not None else None
            if eid is None or not dim.elements[eid].children:
                why = f"a read that leaves it out looks at '{read}', a leaf" if read is not None else "it has no one top element to sum into"
                raise ApiError(f"Removing '{dim.name}' with keep sum needs a total to sum the cells into, and {why}.", leaves[:20],
                               f'Pass keep, the leaf whose cells the cube keeps: {{"remove": "{dim.name}", "keep": "{leaves[0] if leaves else "..."}"}}.')
        else:
            eid = dim.id_of(keep) if isinstance(keep, str) else None
            if eid is None or dim.elements[eid].deleted:
                raise ApiError(f"{keep!r} is not an element of '{dim.name}'.", leaves[:20], "Give keep as a leaf of the dimension, or sum.")
        e = dim.elements[eid]
        if e.children and not summing:
            raise ApiError(f"'{e.name}' is a total of '{dim.name}': keep names the leaf whose cells stay; keep sum sums them into "
                           f"the total a read without '{dim.name}' looks at ('{default_name(dim)}').",
                           [dim.elements[x].name for x in dim.leaves_under(e.id)][:20], "Give keep as a leaf, or sum.")
        model = self._model(sandbox)
        if summing:
            if p in c.type_dimensions:
                raise ApiError(f"Cube '{c.name}' takes its cells' types from '{dim.name}', so their sums would have no one type.", [],
                               f"Remove '{dim.name}' from the cube's type_dimensions first (set_metadata), or keep a leaf.")
            sb_ = self._sandbox(sandbox)
            own = [k for k in sb_.writes if normalise(k[0]) in (normalise(c.name), normalise(input_cube_name(c.name)))]
            if own:
                raise ApiError(f"This sandbox has {len(own)} write{'s' if len(own) != 1 else ''} to cube '{c.name}'; a remove with "
                               "keep sum sums the base's cells.", [", ".join(c.names(k[1]).values()) for k in own[:10]],
                               "Commit or discard those writes first (or make the remove in a sandbox of its own).")
            if any(op["op"] in ("add_cube_dimension", "remove_cube_dimension") and normalise(op["cube"]) == normalise(c.name) for op in sb_.structure):
                raise ApiError(f"Cube '{c.name}' already gained or lost a dimension in this sandbox; a remove with keep sum goes "
                               "in a sandbox of its own.", [], "Commit this sandbox first, then remove in a new one.")
        fmt = getattr(model, "format", 0)
        targets = [c] + [x for x in model.cubes.values() if x.kind == "input" and x.of is not None and normalise(x.of) == normalise(c.name)]
        problems: List[str] = []
        rules: Dict[str, Dict[str, str]] = {}
        for cube in model.cubes.values():
            if cube.deleted or not cube.rules_text:
                continue
            for i, (text, rule) in enumerate(zip(cube.rules_text, cube.rules)):
                why = _remove_problem(cube, rule, targets, p, eid, dim)
                if why is None:
                    new, others = unpin_rule(text, cube.name, model, c.name, dim.name, e.name, fmt)
                    if others:
                        why = f"names {', '.join(repr(o) for o in others)} of '{dim.name}'"
                    elif new != text:
                        rules.setdefault(cube.name, {})[str(i)] = new
                if why is not None:
                    problems.append(f"{cube.name}: rule '{rule.name}' {why}")
        doc = document_with(self.document, [{k: v for k, v in o.items() if k != "was"} for o in self._sandbox(sandbox).structure]) \
            if self.document is not None and sandbox is not None else self.document
        for d in (doc or {}).get("dimensions") or []:
            for sname, spec in (d.get("subsets") or {}).items() if isinstance(d.get("subsets"), dict) else []:
                why = (f"reads each element's value from cells of '{c.name}' along '{dim.name}'"
                       if normalise(d["name"]) == normalise(dim.name) and _subset_problem(spec, c.name, dim, "\x00") is not None
                       else _subset_problem(spec, c.name, dim, e.name))
                if why is not None:
                    problems.append(f"subset '{sname}' of '{d['name']}' {why}")
        if problems:
            n = len(problems)
            raise ApiError(f"{n} rule{'s' if n != 1 else ''} or subset{'s' if n != 1 else ''} of the model depend{'s' if n == 1 else ''} "
                           f"on '{dim.name}' of cube '{c.name}' in a way that has no meaning once it is gone from the cube.", problems[:20],
                           f"Change or delete those first in this sandbox (save_rule and save_subset; delete: true deletes), then "
                           f"remove again. Rules that name '{e.name}' alone are rewritten without it.")
        engine = self._engine(sandbox)
        inputs = engine.input_cells()
        if summing:
            weights = dim.leaves_under(eid)
            made = summed = outside = 0
            texts: List[str] = []
            floats: List[str] = []
            decimals: List[str] = []
            for t in targets:
                out, n, o, tx, fl, dc = sum_over(t, p, weights, inputs.get(t.name) or {}, rounding)
                made, summed, outside = made + len(out), summed + n, outside + o
                texts, floats, decimals = texts + tx, floats + fl, decimals + dc
            for found, what, fix in ((texts, "hold text, which cannot be summed", "Clear them first (write_cells with an empty value), or keep a leaf."),
                                     (floats, "are float, which keep sum does not sum (the sums must be exact)",
                                      "Retype them to a fixed type first (set_metadata), or keep a leaf."),
                                     (decimals, "would sum to more decimals than their type holds",
                                      "Pass round: true to round the sums to the cells' decimals (half away from zero), or keep a leaf.")):
                if found:
                    n = len(found)
                    raise ApiError(f"{n} cell{'s' if n != 1 else ''} of cube '{c.name}' {what}.", found[:10], fix)
            op = {"op": "remove_cube_dimension", "cube": c.name, "dimension": dim.name, "keep": e.name, "sum": True, "rules": rules,
                  **({"round": True} if rounding else {})}
            note = (f"Cube '{c.name}' sums its {summed} input cell{'s' if summed != 1 else ''} over '{dim.name}' into {made} cell"
                    f"{'s' if made != 1 else ''}, each the total '{e.name}' showed"
                    + (f" (rounded to the cells' decimals)" if rounding else "")
                    + (f"; {outside} on leaves outside '{e.name}' are dropped" if outside else "")
                    + ". Rules on the cube are worked out again on the sums: a rule that is not a sum of its parts (a price "
                      "times a quantity) can give other values than its total did. Reverting or restoring past this commit "
                      "brings the cells back as they were.")
            info = {"dimension": dim.name, "summed_into": e.name, "cells_summed": summed, "cells_made": made, "cells_dropped": outside}
            return op, note, info
        dropped = sum(1 for t in targets for coord in (inputs.get(t.name) or {}) if coord[p] != eid)
        kept = sum(1 for t in targets for coord in (inputs.get(t.name) or {}) if coord[p] == eid)
        op = {"op": "remove_cube_dimension", "cube": c.name, "dimension": dim.name, "keep": e.name, "rules": rules}
        note = (f"Cube '{c.name}' keeps its {kept} input cell{'s' if kept != 1 else ''} on '{e.name}' of '{dim.name}' and drops "
                f"{dropped} on its other elements; reverting or restoring past this commit brings them back.")
        info = {"dimension": dim.name, "kept": e.name, "cells_kept": kept, "cells_dropped": dropped}
        return op, note, info

    @staticmethod
    def _restructure_order(cube: str, own: List[str], order: object) -> List[str]:
        """An order step's list: every dimension of the cube once, as the cube names them."""
        if isinstance(order, (str, bytes)) or not isinstance(order, (list, tuple)) or not all(isinstance(x, str) for x in order):
            raise ApiError(f"order must be a list of the cube's dimensions, not {order!r}.", own,
                           "Write order as every dimension of the cube once, in the order to show them.")
        out: List[str] = []
        for x in order:
            hit = next((n for n in own if normalise(n) == normalise(x)), None)
            if hit is None:
                raise ApiError(f"Cube '{cube}' has no dimension '{x}'.", own, "Use one of the cube's dimensions.")
            if hit in out:
                raise ApiError(f"'{hit}' is in the order twice.", own, "Name each dimension once.")
            out.append(hit)
        if len(out) != len(own):
            missing = [n for n in own if n not in out]
            raise ApiError(f"The order leaves out {', '.join(repr(m) for m in missing)}.", own, "Name every dimension of the cube once.")
        return out

    @staticmethod
    def _new_format(model: Model, target: dict, value: str) -> Optional[str]:
        """An element's format or a cube's default format (docs/display-formats.md), checked; "" clears
        it. A format on a dimension no cube takes types and formats from would show on no cell, so it
        is refused, naming the cubes that use the dimension."""
        if value == "":
            return None
        problem = format_problem(value)
        if problem:
            raise ApiError(problem, FORMAT_OPTIONS, FORMAT_SUGGESTION)
        if "element" not in target:
            return value
        dim = model.dimensions[target["dimension"]]
        cubes = [c for c in model.cubes.values() if c.kind == "model" and not c.deleted and any(d is dim for d in c.dims)]
        if any(c.dims[p] is dim for c in cubes for p in c.type_dimensions):
            return value
        el = target["element"]
        if not cubes:
            raise ApiError(f"No cube uses '{dim.name}' yet, so a format on '{el}' would show on no cell.", ["type_dimensions"],
                           f"Set the format once a cube lists '{dim.name}' in its type_dimensions.")
        names = [c.name for c in cubes]
        quoted = ", ".join("'" + n + "'" for n in names)
        raise ApiError(f"No cube takes formats from '{dim.name}': {quoted} use{'s' if len(cubes) == 1 else ''} it "
                       f"without listing it in type_dimensions, so a format on '{el}' would show on no cell.", names,
                       f'List it first: set_metadata with cube and type_dimensions, e.g. ["{dim.name}"]; or give the cube a default_format.')

    @staticmethod
    def _untyped_warning(model: Model, op: dict) -> Optional[str]:
        """An element's type that sets no cell's type: no cube lists its dimension in type_dimensions
        (Dec 5: set_metadata answered "set" and nothing changed). Names the cubes and the fix."""
        t = op["target"]
        if "element" not in t or (op["set"].get("type") is None):
            return None
        dim = model.dimensions[t["dimension"]]
        cubes = [c for c in model.cubes.values() if c.kind == "model" and not c.deleted and any(d is dim for d in c.dims)]
        if any(c.dims[p] is dim for c in cubes for p in c.type_dimensions):
            return None
        el = t["element"]
        if not cubes:
            return (f"No cube uses '{dim.name}' yet, so the type of '{el}' sets no cell's type until a cube lists '{dim.name}' "
                    f"in its type_dimensions.")
        names = ", ".join(f"'{c.name}'" for c in cubes)
        return (f"No cube takes cell types from '{dim.name}': {names} use{'s' if len(cubes) == 1 else ''} it without listing it in "
                f"type_dimensions, so the type of '{el}' changes no cell. To use it: set_metadata with cube and type_dimensions, "
                f'e.g. ["{dim.name}"].')

    @staticmethod
    def _new_type_dimensions(model: Model, target: dict, value: object) -> Optional[list]:
        """The dimensions whose elements set a cube's cell types (Dec 5): the cube's own, in order,
        each once; [] takes them away. Cells retype as type changes do."""
        cube = model.cubes[target["cube"]]
        own = [d.name for d in cube.dims]
        if isinstance(value, str) or not isinstance(value, (list, tuple)) or not all(isinstance(x, str) for x in value):
            raise ApiError(f"type_dimensions must be a list of the cube's dimensions, not {value!r}.", own,
                           'Write type_dimensions like ["Measure"]: the dimensions whose elements\' types set a cell\'s type, first one first; [] for none.')
        out: list = []
        for name in value:
            hit = next((d for d in own if normalise(d) == normalise(name)), None)
            if hit is None:
                raise ApiError(f"Cube '{cube.name}' has no dimension '{name}'.", own, "Name dimensions of the cube; describe_model lists them.")
            if hit in out:
                raise ApiError(f"'{hit}' is in type_dimensions twice.", own, "Name each dimension once.")
            out.append(hit)
        return out or None

    # ----- additions (8a.4) ------------------------------------------------------------------
    def _added(self, sb: _Sandbox, op: dict, what: str, note: str, op_id: Optional[str], cube: Optional[Cube] = None) -> dict:
        self._restructure(sb, op)
        sb.validated = None
        # 8a.5c: not the definition the call just sent (diff_sandbox's structure lists it).
        shown = {k: v for k, v in op.items() if k != "definition"}
        result = {"context": self._context(cube, sb.id), "changes": [shown],
                  "note": f"{what} in sandbox {sb.id}: {note} commit_sandbox makes it part of the model."}
        if op_id:
            sb.ops[op_id] = result
        return result

    @staticmethod
    def _definition_object(value: object, what: str, example: str) -> dict:
        if not isinstance(value, Mapping) or not isinstance(value.get("name"), str) or not value["name"].strip():
            raise ApiError(f"{what} must be a format 1 {what} object with a name, not {value!r}.", ["name"], f"Write {what} like {example}.")
        return copy.deepcopy(dict(value))

    def rename(self, kind: object, old: object, new: object, dimension: Optional[str] = None, sandbox: Optional[str] = None,
               op_id: Optional[str] = None) -> dict:
        """Rename an element, dimension, cube or attribute (8b.1). Everything that names it is
        rewritten in the sandbox (outlines, metadata, subsets, links, rule texts) and its id and
        data stay; diff_sandbox lists the rewritten rules. The undo is the rename back."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        kinds = ["element", "dimension", "cube", "attribute"]
        if kind not in kinds:
            raise ApiError(f"Cannot rename a {kind!r}.", kinds, 'Pass kind: "element", "dimension", "cube" or "attribute".')
        if not isinstance(old, str) or not old.strip():
            raise ApiError("Give the name to rename (from).", ["from"], f'Pass from, the {kind}\'s name now.')
        if not isinstance(new, str) or not new.strip():
            raise ApiError("Give the new name (to).", ["to"], f'Pass to, the {kind}\'s new name.')
        new = " ".join(new.split())
        if is_system_name(new) or is_system_name(old):
            raise ApiError("Names starting with '#_' belong to Niisa and cannot be given or renamed.", [],
                           "Rename the dimension or cube they come from; its #_ names follow.")
        model = self._model(sandbox)
        op: dict = {"op": "rename", "kind": kind}
        if kind in ("element", "attribute"):
            if dimension is None:
                raise ApiError(f"Renaming an {kind} needs its dimension.", list(model.dimensions), "Pass dimension.")
            dim = self._dimension(dimension, sandbox)
            op["dimension"] = dim.name
            if kind == "element":
                el = next((e for e in dim.live() if normalise(e.name) == normalise(old)), None)
                if el is None:
                    hint = " It is an alias; rename the element by its name." if dim.has(old) else ""
                    raise ApiError(f"Dimension '{dim.name}' has no element named '{old}'.{hint}",
                                   closest(old, [e.name for e in dim.live()]) or [], "Name the element as it is now.")
                if dim.has(new) and dim.resolve(new).id != el.id:
                    raise ApiError(f"'{new}' already names an element or alias of '{dim.name}'.", [new], "Choose a name no element or alias has.")
                old = el.name
            else:
                have = dim.live_attributes()  # Dec 5: a deleted attribute gives up its name (_retirements)
                a = next((n for n in dim.live_attributes() if normalise(n) == normalise(old)), None)
                if a is None:
                    raise ApiError(f"Dimension '{dim.name}' has no attribute '{old}'.", dim.live_attributes(), "Name one of its attributes.")
                if any(normalise(n) == normalise(new) and n != a for n in have):
                    raise ApiError(f"Dimension '{dim.name}' already has attribute '{new}'.", have, "Choose another name.")
                old = a
        elif kind == "dimension":
            dim = self._dimension(old, sandbox)
            live = [n for n, d in model.dimensions.items() if not d.deleted]
            if any(normalise(n) == normalise(new) and n != dim.name for n in live):
                raise ApiError(f"There is already a dimension '{new}'.", live, "Choose another name.")
            old = dim.name
        else:
            c = self._cube(old, sandbox)
            if c.kind not in ("model", "link"):
                raise ApiError(f"Cube '{c.name}' is generated; rename what it comes from.", [], "Rename its dimension or cube.")
            live = [n for n, x in model.cubes.items() if not x.deleted]
            if any(normalise(n) == normalise(new) and n != c.name for n in live):
                raise ApiError(f"There is already a cube '{new}'.", live, "Choose another name.")
            old = c.name
        if old == new:
            raise ApiError(f"'{old}' already has that name.", [old], "Give a different name.")
        op.update({"from": old, "to": new})
        before = document_with(self.document, list(sb.structure)) if self.document is not None else None
        result = self._added(sb, op, "Renamed", "everything that names it now uses the new name;", op_id)
        if before is not None:
            from .structure import rule_name as _rn, rule_text as _rt
            after = document_with(self.document, list(sb.structure))
            rewritten = [{"cube": ca["name"], "rule": _rn(ra), "was": _rt(rb), "now": _rt(ra)}
                         for cb, ca in zip(before.get("cubes") or [], after.get("cubes") or [])
                         for rb, ra in zip(cb.get("rules") or [], ca.get("rules") or []) if _rt(rb) != _rt(ra)]
            if rewritten:
                result["rules_rewritten"] = rewritten
        return result

    def move_element(self, dimension: object, element: object, from_parent: Optional[str] = None, to_parent: Optional[str] = None,
                     weight: object = None, before: Optional[str] = None, sandbox: Optional[str] = None,
                     op_id: Optional[str] = None, move_to: Optional[str] = None, clear: Optional[bool] = None,
                     keep_value: Optional[bool] = None) -> dict:
        """Move an element (with what is under it) from one parent to another, reweight it in
        place (from = to), share it under a further parent (to only), or take it out of a parent
        (from only), in a sandbox (8b). Its id and cells stay; the answer lists the totals whose
        make-up changes. The undo moves it back. Dec 5 (G2): to may be a leaf holding inputs,
        which becomes a total: they move to the element (move_to, a leaf) or are cleared (clear),
        as add_elements under a leaf. G3: the last child's move out of a total makes it a leaf;
        keep_value keeps the total's values, as the sandbox read them just before, as its inputs
        (written under KEPT; cells a rule calculates once it is a leaf are left to the rule)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        dim = self._dimension(dimension, sandbox)

        def find(name: object, what: str):
            if not isinstance(name, str) or not name.strip() or not dim.has(name):
                names = [e.name for e in dim.live()]
                raise ApiError(f"Dimension '{dim.name}' has no element '{name}' ({what}).", closest(str(name), names) or names[:20],
                               "Name an element of the dimension; search_elements finds one.")
            return dim.resolve(name)

        el = find(element, "element")
        frm = find(from_parent, "from") if from_parent is not None else None
        to = find(to_parent, "to") if to_parent is not None else None
        if frm is None and to is None:
            raise ApiError("Give from (the parent to take it from), to (the parent to put it under), or both.", ["from", "to"],
                           "Pass from and to to move it; the same parent in both with weight to reweight it.")
        parents = {p: w for p, w in el.parents}
        if frm is not None and frm.id not in parents:
            raise ApiError(f"'{el.name}' is not under '{frm.name}' in '{dim.name}'.", [dim.elements[p].name for p in parents] or ["(no parents)"],
                           "Name one of its parents as from, or leave from out to add a parent.")
        same = frm is not None and to is not None and frm.id == to.id
        if weight is not None:
            try:
                parse_weight(weight, f"'{el.name}'")
            except Exception:  # noqa: BLE001
                raise ApiError(f"Weight {weight!r} is not a number or fraction.", ["1", "-1", "0", "0.5", "1/12"],
                               "Give an integer, a decimal or a fraction such as 1/24.") from None
        kept: List[Tuple[str, Coord, Decimal]] = []
        if keep_value is not None and not isinstance(keep_value, bool):
            raise ApiError(f"keep_value must be true or false, not {keep_value!r}.", ["keep_value"],
                           "Pass keep_value: true to keep the total's values as its inputs once it is a leaf.")
        if keep_value:
            if frm is None:
                raise ApiError("keep_value goes with from: the total the element leaves, which becomes a leaf.", ["from"],
                               "Pass from (the total whose last child this is), or leave keep_value out.")
            others = [dim.elements[c].name for c, _ in frm.children if c != el.id]
            if same or others:
                raise ApiError(f"keep_value is for the last child's move out of a total; '{frm.name}' stays a total"
                               + (f" (it has {', '.join(others[:5])})." if others else "."), others[:20] or [frm.name],
                               "Move the other children out first, then pass keep_value on the last one's move.")
            kept = self._total_values(sb, self._model(sandbox), dim, frm.id)
        if (move_to is not None or clear is not None) and to is None:
            raise ApiError("move_to and clear go with to: a leaf that becomes a total.", ["to"],
                           "Pass to (the leaf), with move_to (the element, for the leaf's inputs) or clear: true.")
        if clear is not None and not isinstance(clear, bool):
            raise ApiError(f"clear must be true or false, not {clear!r}.", ["clear"], "Pass clear: true to clear the leaf's inputs.")
        if move_to is not None and clear:
            raise ApiError("Give move_to or clear, not both.", ["move_to", "clear"], "Move the leaf's inputs to the element, or clear them.")
        if to is not None:
            if (move_to is not None or clear) and not to.is_leaf:
                raise ApiError(f"'{to.name}' is a total already; move_to and clear are for a leaf that becomes one.", ["to"],
                               "Leave move_to and clear out when moving under a total.")
            if move_to is not None:
                if not isinstance(move_to, str) or not dim.has(move_to) or dim.resolve(move_to).id != el.id:
                    raise ApiError(f"move_to names '{move_to}', which is not the element moved under '{to.name}'.", [el.name],
                                   f"Pass move_to: '{el.name}' to move the leaf's inputs to it, or clear: true.")
                if not el.is_leaf:
                    raise ApiError(f"'{el.name}' is a total, so it cannot hold the leaf's inputs.", ["clear"],
                                   "Move a leaf under it to hold them (add_elements under the leaf, with move_to), or pass clear: true.")
                written = self._written_on(sb, self._model(sandbox), dim, el.id)
                if written:
                    raise ApiError(f"This sandbox has written {written} cell{'s' if written != 1 else ''} of '{el.name}'; the leaf's inputs "
                                   "would land among them.", [el.name],
                                   "Commit or discard those writes first, then move it with move_to in a sandbox of its own.")
                move_to = el.name
            if to.id == el.id or el.id in {a for a in self._above(dim, to.id)}:
                raise ApiError(f"'{to.name}' is '{el.name}' or under it, so '{el.name}' cannot go under it.", [to.name],
                               "Pick a parent that is not below the element.")
            if not same and to.id in parents:
                raise ApiError(f"'{el.name}' is already under '{to.name}'.", [to.name],
                               "Pass from and to both as that parent with weight to reweight it, or pick another parent.")
            if before is not None:
                kids = [dim.elements[c] for c, _ in to.children if c != el.id]
                b = next((k for k in kids if normalise(k.name) == normalise(str(before))), None)
                if b is None:
                    raise ApiError(f"'{before}' is not a child of '{to.name}'.", [k.name for k in kids][:20],
                                   "Name a child of to as before, or leave it out to put the element last.")
                before = b.name
        elif before is not None or weight is not None:
            raise ApiError("before and weight need to (where it goes).", ["to"], "Pass to as well, or leave before and weight out.")
        if same and weight is None and before is None:
            raise ApiError(f"Moving '{el.name}' under '{to.name}' where it is already changes nothing.", ["weight", "before"],  # type: ignore[union-attr]
                           "Pass weight to reweight it, or before to put it before another child.")
        op = {"op": "move_element", "dimension": dim.name, "element": el.name, "from": frm.name if frm else None,
              "to": to.name if to else None, "weight": weight, "before": before}
        if move_to is not None:
            op["move_to"] = move_to
        if clear:
            op["clear"] = True
        if keep_value:
            op["keep_value"] = True
        before_model = self._model(sandbox)
        old = before_model.dimensions[dim.name]
        old_above = {old.elements[a].name for a in self._above(old, el.id)}
        old_to = {old.elements[a].name for a in self._above(old, to.id)} | {to.name} if same else set()  # type: ignore[union-attr]
        result = self._added(sb, op, "Moved", "its cells stay; totals above its old and new places change;", op_id)
        new = self._model(sandbox).dimensions[dim.name]
        # by name: an element new in the sandbox may have another id once the model is compiled again
        new_above = {new.elements[a].name for a in self._above(new, new.resolve(el.name).id)}
        changed = sorted((old_above ^ new_above) | old_to, key=lambda n: new.resolve(n).id)
        result["totals_changed"] = changed[:50]
        if len(changed) > 50:
            result["totals_changed_count"] = len(changed)
        flipped = [x.name for x in (to, frm) if x is not None and x.is_leaf != new.resolve(x.name).is_leaf]
        if flipped:
            self._report_areas(result, before_model, self._model(sandbox), dim.name, flipped + [el.name])
        if keep_value:
            try:
                n, ruled = self._keep_values(sb, self._model(sandbox), kept)
            except NiisaError:
                self.undo_structure(sandbox)  # the move goes with its values, or not at all
                raise
            result["values_kept"] = n
            result["note"] += (f" {n} value{'s' if n != 1 else ''} of '{frm.name}', as read just before, {'are' if n != 1 else 'is'} kept as "  # type: ignore[union-attr]
                               "its inputs (written in this sandbox, so later changes to the element moved do not reach the total).")
            if ruled:
                result["values_left_to_rules"] = ruled
                result["note"] += f" {ruled} more {'are' if ruled != 1 else 'is'} calculated by rules once it is a leaf, and left to them."
        if op_id:
            sb.ops[op_id] = result
        return result

    @classmethod
    def _report_areas(cls, result: dict, before: Model, after: Model, dimension: str, names: Sequence[str]) -> None:
        """Dec 5 (rule-area report): a leaf that became a total, or a total that became a leaf,
        moves rules' areas: a rule for leaves now calculates the new leaves and no longer the new
        total, and the reverse. Lists each rule and element whose area there changed, with the
        cells it covers at the element before and after (the other dimensions at the leaves the
        rule's target allows), so the agent knows which rules to check. A rule that would now
        calculate cells holding inputs is refused by the rebuild, as for a new rule."""
        found = []
        for c in sorted(after.cubes.values(), key=lambda c: c.name):  # by name, as Rust: not by history
            positions = [p for p, d in enumerate(c.dims) if d.name == dimension]
            old = before.cubes.get(c.name)
            # A deleted cube keeps its rules and id, but no name reaches it: not reported.
            if c.deleted or not c.rules or not positions or old is None:
                continue
            for r in c.rules:
                was = next((x for x in old.rules if x.name == r.name), None)
                for n in names:
                    b = sum(cls._area_at(old, was, p, n) for p in positions) if was is not None else 0
                    a = sum(cls._area_at(c, r, p, n) for p in positions)
                    if a != b:
                        found.append({"cube": c.name, "rule": r.name, "element": n, "cells_before": b, "cells_after": a})
        if not found:
            return
        result["rules_area_changed"] = found[:50]
        if len(found) > 50:
            result["rules_area_changed_count"] = len(found)
        rules = sorted({(f["cube"], f["rule"]) for f in found})
        result["note"] += (f" The area of {len(rules)} rule{'s' if len(rules) != 1 else ''} changed with it (rules_area_changed: the cells each "
                           "covers at the element, before and after): check that each still calculates what it should.")

    @staticmethod
    def _area_at(cube: Cube, rule, pos: int, name: str) -> int:
        """The cells `rule` covers where position `pos` is the element `name`, every other
        position at a leaf its target allows (0 if the element is outside its target or level)."""
        dim = cube.dims[pos]
        if not dim.has(name):
            return 0
        e = dim.resolve(name).id
        allowed = rule.target_sets.get(pos)
        if allowed is not None and e not in allowed:
            return 0
        leaf = dim.is_leaf(e)
        if rule.level == "leaf_only" and not leaf or rule.level == "totals_only" and leaf:
            return 0
        n = 1
        for q, d in enumerate(cube.dims):
            if q != pos:
                a = rule.target_sets.get(q)
                n *= sum(1 for x in (a if a is not None else d.leaf_ids) if d.is_leaf(x))
        return n

    def _total_values(self, sb: "_Sandbox", model: Model, dim: Dimension, total: int) -> List[Tuple[str, Coord, Decimal]]:
        """G3: a total's values as the sandbox reads them, at every cell where an element under it
        holds a leaf value (input or rule result), by cube; fixed numbers only (text and float
        cells left out), zeros left out."""
        leaves = dim.leaf_set_under(total)
        out: List[Tuple[str, Coord, Decimal]] = []
        for c in model.cubes.values():
            at = [p for p, d in enumerate(c.dims) if d is dim]
            if c.kind != "model" or not at:
                continue
            if len(at) > 1:
                raise ApiError(f"Cube '{c.name}' uses '{dim.name}' more than once, so keep_value cannot tell which of its totals to keep.",
                               [c.name], "Leave keep_value out, and write the values the leaf should hold after the move.")
            p = at[0]
            for k in sorted({k[:p] + (total,) + k[p + 1:] for k in sb.engine.leaf[c.name] if k[p] in leaves}):
                if c.cell_type(k).kind != "fixed":
                    continue
                v = sb.engine.value(c.name, k)
                if isinstance(v, Decimal) and v != 0:
                    out.append((c.name, k, v))
        return out

    def _keep_values(self, sb: "_Sandbox", model: Model, kept: Sequence[Tuple[str, Coord, Decimal]]) -> Tuple[int, int]:
        """G3: the kept values written to the total that is now a leaf, under KEPT, except where a
        rule calculates the cell; (written, left to rules)."""
        by_cube: Dict[str, Dict[Coord, Optional[Decimal]]] = {}
        ruled = 0
        for cname, coord, value in kept:
            c = model.cubes[cname]
            rule = sb.engine._winning(c, coord)
            if rule is not None and sb.engine.stets_at(cname, coord) is None:
                ruled += 1
                continue
            by_cube.setdefault(cname, {})[coord] = c.check_input(coord, value)
        for cname, planned in by_cube.items():
            self._apply_planned(sb, model.cubes[cname], planned, KEPT, [], {})
        return sum(len(x) for x in by_cube.values()), ruled

    @staticmethod
    def _written_on(sb: "_Sandbox", model: Model, dim: Dimension, element: int) -> int:
        """How many of a sandbox's own writes land on an element of a dimension (G2)."""
        n = 0
        for (cname, coord), w in sb.writes.items():
            c = model.cubes.get(cname)
            if c is not None and w.op_id not in (DELETED, RETYPED, GROWN) and any(d is dim and coord[p] == element for p, d in enumerate(c.dims)):
                n += 1
        return n

    def delete_element(self, dimension: object, element: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Delete an element, in a sandbox (8b). Refused while a rule, subset, link or the
        dimension's default names it, or when it is the dimension's last element; a hierarchy
        it tops goes with it, and a total whose last child it was becomes a leaf.
        Its input cells (and attribute values) are cleared in the sandbox and counted; its
        children stay. It keeps its id, so reverting the commit brings it back with its cells,
        parents and metadata."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        dim = self._dimension(dimension, sandbox)
        if not isinstance(element, str) or not element.strip() or not dim.has(element):
            names = [e.name for e in dim.live()]
            raise ApiError(f"Dimension '{dim.name}' has no element '{element}'.", closest(str(element), names) or names[:20],
                           "Name an element of the dimension; search_elements finds one.")
        el = dim.resolve(element)
        if len(dim.live()) == 1:
            raise ApiError(f"'{el.name}' is the only element of '{dim.name}'.", [el.name], "A dimension keeps at least one element.")
        depends = self._names_it(sb, dim, el.name)
        if depends:
            raise StructureError(f"{len(depends)} thing{'s name' if len(depends) != 1 else ' names'} '{el.name}', so it cannot be deleted yet.", depends,
                                 "Change or delete each first (save_rule, save_subset, set the default), then delete it.")
        op = {"op": "delete_element", "dimension": dim.name, "element": el.name}
        old = self._model(sandbox).dimensions[dim.name]
        above = {old.elements[a].name for a in self._above(old, el.id)}
        before = sum(1 for w in sb.writes.values() if w.op_id == DELETED)
        result = self._added(sb, op, "Deleted", "its cells are cleared and its children stay; reverting the commit brings it back;", op_id)
        cleared: Dict[str, int] = {}
        for (cname, _), w in sb.writes.items():
            if w.op_id == DELETED:
                cleared[cname] = cleared.get(cname, 0) + 1
        result["cells_cleared"] = sum(cleared.values()) - before
        result["cells_cleared_by_cube"] = cleared
        new = self._model(sandbox).dimensions[dim.name]
        result["totals_changed"] = sorted(above, key=lambda n: new.resolve(n).id)[:50]
        if op_id:
            sb.ops[op_id] = result
        return result

    def list_functions(self) -> dict:
        """The functions and operators rules can use (8b): how to write each, its arguments, a
        summary and an example."""
        from .functions import agent_table
        return {"functions": agent_table(),
                "note": "Write a function as name(arguments) and an operator between its operands; [references] read cells, Cube![...] another cube."}

    EXPORT_INLINE = 10_000  # rows an export returns as text; more go to a file

    def export(self, what: object, name: object, rule_values: bool = False, file: object = None) -> dict:
        """Export as CSV text (or a file in the import folder, which load_data and load_dimension
        read): a cube's input cells (rule_values: every leaf cell with a value, rule results too),
        a dimension's elements, parents, weights and types, a dimension's attribute values, or a
        cube's rules as text. The committed model, as the Explorer's exports."""
        whats = ["cube", "dimension", "attributes", "rules"]
        if what not in whats:
            raise ApiError(f"Cannot export {what!r}.", whats, "Export a cube, a dimension, a dimension's attributes or a cube's rules.")
        if not isinstance(name, str) or not name.strip():
            raise ApiError(f"Name the {'dimension' if what in ('dimension', 'attributes') else 'cube'} to export.", ["name"],
                           "Pass name, for example {\"what\": \"cube\", \"name\": \"Sales\"}.")
        if not isinstance(rule_values, bool):
            raise ApiError(f"rule_values must be true or false, not {rule_values!r}.", ["rule_values"], "Pass rule_values: true to include rule results.")
        if rule_values and what != "cube":
            raise ApiError("rule_values goes with a cube export.", ["rule_values"], "Leave it out, or export a cube.")
        if file is not None:
            from . import loading
            if not isinstance(file, str) or not loading.safe_name(file) or "/" in file or not file.lower().endswith((".csv", ".txt")):
                raise ApiError(f"{file!r} cannot name an export file.", ["file"], 'Give a file name ending in .csv (rules: .txt), such as "sales.csv".')
        if what == "rules":
            cube = self._cube(name)
            text = "\n\n".join(cube.rules_text) + "\n" if cube.rules_text else ""
            rows = len(cube.rules_text)
            header: List[str] = []
            table: List[List[str]] = []
        elif what == "dimension":
            dim = self._dimension(name)
            header = ["element", "parent", "weight", "type"]
            table = []
            has_parent = {c for e in dim.elements if not e.deleted for c, _ in e.children}
            kind = lambda e: str(e.numeric_type) if e.numeric_type is not None else ("total" if e.children else "numeric")  # noqa: E731
            if limited(dim):  # security step 1c: readable elements, each under its nearest readable ancestors
                for e in dim.elements:
                    if e.deleted or not sees(dim, e.id):
                        continue
                    ups = seen_parents(dim, e.id)
                    if not ups:
                        table.append([e.name, "", "", kind(e)])
                    for p, w in ups:
                        table.append([e.name, dim.elements[p].name, str(weight_text(w)), kind(e)])
            for e in ([] if limited(dim) else dim.elements):
                if e.deleted:
                    continue
                if e.id not in has_parent:
                    table.append([e.name, "", "", kind(e)])
                for c, w in e.children:
                    child = dim.elements[c]
                    table.append([child.name, e.name, str(weight_text(w)), kind(child)])
            rows = len(table)
        else:
            if what == "attributes":
                cube = self.model.cubes[attribute_cube_name(self._dimension(name).name)]
            else:
                cube = self._cube(name)
            shown = getattr(cube, "order", None) or list(range(len(cube.dims)))  # columns in the cube's order (restructure_cube)
            header = [cube.dims[p].name for p in shown] + ["value"]
            leaf = self.base.leaf.get(cube.name, {})
            levels = cube_levels(cube.dims, cube.name)
            keys = sorted(k for k, v in leaf.items() if v is not None and (rule_values or cube.kind == "attribute" or self.base._winning(cube, k) is None
                                                                    or self.base.stets_at(cube.name, k) is not None))  # an input where its rule stets (4b.2c)
            table = []
            for k in keys:
                if any(cube.dims[p].elements[e].deleted for p, e in enumerate(k)):
                    continue  # a cell under a deleted element cannot be read or loaded back
                if levels is not None and cell_level(levels, k) == 0:
                    continue  # security step 2: a cell the caller may not read
                v = self.base.value(cube.name, k)
                if v is None:
                    continue
                out_v = _out(v)
                table.append([cube.dims[p].elements[k[p]].name for p in shown] + [out_v if isinstance(out_v, str) else json.dumps(out_v)])
            rows = len(table)
        if what != "rules":
            def field(f: str) -> str:
                return '"' + f.replace('"', '""') + '"' if any(ch in f for ch in ',"\n\r') else f
            text = "".join(",".join(field(f) for f in r) + "\n" for r in [header] + table)
        if file is None and rows > self.EXPORT_INLINE:
            raise ApiError(f"The export has {rows} rows; at most {self.EXPORT_INLINE} come back as text.", ["file"],
                           "Pass file (a name such as \"export.csv\") to write it to the import folder instead.")
        out: dict = {"context": self._context(None, None), "what": what, "name": name, "rows": rows}
        if file is None:
            out["content"] = text
            return out
        from . import loading
        folder = loading.import_folder(self.import_dir)
        if folder is None:
            raise ApiError("This server has no import folder, so it cannot write files.", None, "Leave file out to get the export as text.")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / file).write_text(text, encoding="utf-8")
        out["file"] = file
        out["note"] = "Written to the import folder: load_data or load_dimension can read it by this name."
        return out

    def save_link(self, link: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Add a link (a read-only cube holding a slice of another model's cube), or replace the
        one of that name, in a sandbox (8b). The server checks the source when it is given; the
        link is filled once committed (in the sandbox it reads empty)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        definition = self._definition_object(link, "link", '{"name": "Payroll", "model": "HR", "cube": "Payroll", '
                                                           '"pins": {"Payroll Measure": "Base Salary"}, "map": {"Version": "Version", "Month": "Month"}}')
        name = " ".join(definition["name"].split())
        definition["name"] = name
        model = self._model(sandbox)
        same = next((n for n, c in model.cubes.items() if normalise(n) == normalise(name) and not (c.kind == "link" or c.deleted)), None)
        if same is not None:
            raise ApiError(f"'{same}' already names a cube of this model.", [same], "Give the link its own name.")
        op = {"op": "save_link", "link": name, "definition": definition}
        result = self._added(sb, op, "Saved", "it is filled when committed (in this sandbox it reads empty); rules read it as "
                                            f"{name}![...];", op_id)
        return result

    def delete_link(self, link: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Delete a link, in a sandbox (8b). Refused while rules read it. Its cube keeps its id,
        hidden, and is filled no more; reverting the commit brings it back."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        doc = self._sandbox_document(sb)
        names = [l.get("name") for l in doc.get("links") or [] if isinstance(l, dict) and l.get("deleted") is not True]
        name = next((n for n in names if isinstance(link, str) and normalise(str(n)) == normalise(link)), None)
        if name is None:
            raise ApiError(f"There is no link '{link}'.", names or ["(no links)"], "Name one of the model's links; describe_model lists them.")
        depends = self._rules_reading(sb, str(name))
        if depends:
            n = len(depends)
            raise StructureError(f"{n} rule{'s read' if n != 1 else ' reads'} link '{name}', so it cannot be deleted yet.", depends,
                                 "Change or delete those rules first (save_rule), then delete it.")
        op = {"op": "delete_link", "link": name}
        return self._added(sb, op, "Deleted", "it is hidden and filled no more; reverting the commit brings it back;", op_id)

    def _rules_reading(self, sb: "_Sandbox", cube: str) -> List[str]:
        """The rules of live cubes (other than `cube`) that read cube `cube`."""
        from .renames import rename_rule
        from .structure import rule_name as _rn, rule_text as _rt
        doc = self._sandbox_document(sb)
        model = self._model(sb.id)
        probe = {"op": "rename", "kind": "cube", "from": cube, "to": "#_probe\u0000"}
        fmt = 1 if doc.get("format") == 1 else 0
        return [f"rule '{_rn(r)}' of cube '{x['name']}'" for x in doc.get("cubes") or []
                if normalise(x["name"]) != normalise(cube) and not x.get("deleted")
                for r in x.get("rules") or [] if rename_rule(_rt(r), x["name"], model, probe, fmt) != _rt(r)]

    def delete_cube(self, cube: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Delete a cube, in a sandbox (8b). Refused while another cube's rules read it. It keeps
        its id, rules and cells, hidden (cells_kept counts its inputs), so reverting the commit
        brings it back as it was."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        c = self._cube(str(cube), sandbox)
        if c.kind != "model":
            raise ApiError(f"Cube '{c.name}' is {'a link' if c.kind == 'link' else 'generated'}; it cannot be deleted.", [],
                           "Delete a link by changing the model's links; an attribute cube goes with its attributes.")
        from .renames import rename_rule
        from .structure import rule_name as _rn, rule_text as _rt
        doc = self._sandbox_document(sb)
        model = self._model(sandbox)
        probe = {"op": "rename", "kind": "cube", "from": c.name, "to": "#_probe\u0000"}
        fmt = 1 if doc.get("format") == 1 else 0
        depends = [f"rule '{_rn(r)}' of cube '{x['name']}'" for x in doc.get("cubes") or []
                   if normalise(x["name"]) != normalise(c.name) and not x.get("deleted")
                   for r in x.get("rules") or [] if rename_rule(_rt(r), x["name"], model, probe, fmt) != _rt(r)]
        if depends:
            n = len(depends)
            raise StructureError(f"{n} rule{'s read' if n != 1 else ' reads'} cube '{c.name}', so it cannot be deleted yet.", depends,
                                 "Change or delete those rules first (save_rule), then delete it.")
        kept = len(self._inputs(self._engine(sandbox)).get(c.name, {}))
        op = {"op": "delete_cube", "cube": c.name}
        result = self._added(sb, op, "Deleted", "it is hidden with its rules and cells; reverting the commit brings it back;", op_id)
        result["cells_kept"] = kept
        if op_id:
            sb.ops[op_id] = result
        return result

    def delete_attribute(self, dimension: object, attribute: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Delete an attribute, in a sandbox (8b). Refused while a rule, subset or the dimension's
        display_alias uses it. Its values are cleared in the sandbox (cells_cleared counts them);
        it stays declared, hidden, so reverting the commit brings it back with its values."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        dim = self._dimension(dimension, sandbox)
        live = dim.live_attributes()
        a = next((n for n in live if isinstance(attribute, str) and normalise(n) == normalise(attribute)), None)
        if a is None:
            raise ApiError(f"Dimension '{dim.name}' has no attribute '{attribute}'.", live or ["(no attributes)"], "Name one of its attributes.")
        depends = [f"the display_alias of '{dim.name}'"] if dim.display_alias and normalise(dim.display_alias) == normalise(a) else []
        from .renames import rename_document, rename_rule
        from .structure import rule_name as _rn, rule_text as _rt
        doc = self._sandbox_document(sb)
        model = self._model(sandbox)
        probe = {"op": "rename", "kind": "attribute", "dimension": dim.name, "from": a, "to": "#_probe\u0000"}
        fmt = 1 if doc.get("format") == 1 else 0
        depends += [f"rule '{_rn(r)}' of cube '{x['name']}'" for x in doc.get("cubes") or [] if not x.get("deleted")
                    for r in x.get("rules") or [] if rename_rule(_rt(r), x["name"], model, probe, fmt) != _rt(r)]
        after = copy.deepcopy(doc)
        rename_document(after, probe)
        d0 = next(d for d in doc["dimensions"] if normalise(d["name"]) == normalise(dim.name))
        d1 = next(d for d in after["dimensions"] if normalise(d["name"]) == normalise(dim.name))
        depends += [f"subset '{k}' of '{dim.name}'" for k, v in (d0.get("subsets") or {}).items() if (d1.get("subsets") or {}).get(k) != v]
        depends += [f"the grant of role '{g.get('role')}' on attribute '{a}'" for g in d0.get("grants") or [] if isinstance(g, dict)
                    and isinstance(g.get("attribute"), str) and normalise(g["attribute"]) == normalise(a)]
        if depends:
            n = len(depends)
            raise StructureError(f"{n} thing{'s use' if n != 1 else ' uses'} attribute '{a}' of '{dim.name}', so it cannot be deleted yet.", depends,
                                 "Change or delete those first (save_rule, save_subset, set_metadata display_alias, save_grant), then delete it.")
        before = sum(1 for w in sb.writes.values() if w.op_id == DELETED)
        op = {"op": "delete_attribute", "dimension": dim.name, "attribute": a}
        result = self._added(sb, op, "Deleted", "its values are cleared and it is hidden; reverting the commit brings it back;", op_id)
        result["cells_cleared"] = sum(1 for w in sb.writes.values() if w.op_id == DELETED) - before
        if op_id:
            sb.ops[op_id] = result
        return result

    def delete_dimension(self, dimension: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Delete a dimension, in a sandbox (8b). Refused while a cube uses it or a rule or link
        names it. It keeps its id and attribute values, hidden with its attribute cube
        (cells_kept counts those values), so reverting the commit brings it back as it was."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        dim = self._dimension(dimension, sandbox)
        if is_system_name(dim.name):
            raise ApiError(f"Dimension '{dim.name}' is generated; it goes with what it comes from.", [], "Delete the attributes or the dimension it belongs to.")
        model = self._model(sandbox)
        depends = [f"cube '{c.name}'" for c in model.cubes.values() if c.kind in ("model", "link") and not c.deleted and dim in c.dims]
        if not depends:
            from .renames import rename_document, rename_rule
            from .structure import rule_name as _rn, rule_text as _rt
            doc = self._sandbox_document(sb)
            probe = {"op": "rename", "kind": "dimension", "from": dim.name, "to": "#_probe\u0000"}
            fmt = 1 if doc.get("format") == 1 else 0
            depends = [f"rule '{_rn(r)}' of cube '{x['name']}'" for x in doc.get("cubes") or [] if not x.get("deleted")
                       for r in x.get("rules") or [] if rename_rule(_rt(r), x["name"], model, probe, fmt) != _rt(r)]
            after = copy.deepcopy(doc)
            rename_document(after, probe)
            depends += [f"link '{l0.get('name')}'" for l0, l1 in zip(doc.get("links") or [], after.get("links") or []) if l0 != l1]
        if depends:
            n = len(depends)
            raise StructureError(f"{n} thing{'s use' if n != 1 else ' uses'} dimension '{dim.name}', so it cannot be deleted yet.", depends,
                                 "Delete or change those first (delete_cube, save_rule), then delete it.")
        attrs = next((c for c in model.cubes.values() if c.kind == "attribute" and c.of == dim.name), None)
        kept = len(self._inputs(self._engine(sandbox)).get(attrs.name, {})) if attrs is not None else 0
        op = {"op": "delete_dimension", "dimension": dim.name}
        result = self._added(sb, op, "Deleted", "it is hidden with its attribute values; reverting the commit brings it back;", op_id)
        result["cells_kept"] = kept
        if op_id:
            sb.ops[op_id] = result
        return result

    def _names_it(self, sb: "_Sandbox", dim: Dimension, name: str) -> List[str]:
        """What names element `name` of `dim` in the sandbox's document: rules, subsets, links,
        the default (8b: a delete is refused while any does)."""
        from .renames import rename_document, rename_rule
        from .structure import rule_name as _rn, rule_text as _rt
        doc = self._sandbox_document(sb)
        probe = {"op": "rename", "kind": "element", "dimension": dim.name, "from": name, "to": "#_probe\u0000"}
        model = self._model(sb.id)
        fmt = 1 if doc.get("format") == 1 else 0
        out: List[str] = []
        if dim.default is not None and dim.elements[dim.default].name == name:
            out.append(f"the default of '{dim.name}'")
        if dim.closed_through is not None and dim.elements[dim.closed_through].name == name:
            out.append(f"the closed_through of '{dim.name}'")
        for c in doc.get("cubes") or []:
            for r in c.get("rules") or []:
                if rename_rule(_rt(r), c["name"], model, probe, fmt) != _rt(r):
                    out.append(f"rule '{_rn(r)}' of cube '{c['name']}'")
        after = copy.deepcopy(doc)
        rename_document(after, probe)
        d0 = next(d for d in doc["dimensions"] if normalise(d["name"]) == normalise(dim.name))
        d1 = next(d for d in after["dimensions"] if normalise(d["name"]) == normalise(dim.name))
        for k, v in (d0.get("subsets") or {}).items():
            if (d1.get("subsets") or {}).get(k) != v:
                out.append(f"subset '{k}' of '{dim.name}'")
        for l0, l1 in zip(doc.get("links") or [], after.get("links") or []):
            if l0 != l1:
                out.append(f"link '{l0.get('name')}'")
        return out

    @staticmethod
    def _above(dim: Dimension, eid: int) -> List[int]:
        """Every element above `eid`, each once."""
        out: List[int] = []
        stack = [p for p, _ in dim.elements[eid].parents]
        seen = set()
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            out.append(p)
            stack.extend(q for q, _ in dim.elements[p].parents)
        return out

    def follow_renames(self, source: str, ops: List[dict]) -> dict:
        """8b.1: this model's links follow renames committed in model `source`: the relink
        operations in a sandbox of their own, committed as one version. Called by the server."""
        sid = self.create_sandbox(f"links follow {source}")["sandbox"]
        sb = self._sandbox(sid)
        for op in ops:
            op = dict(op)
            self._restructure(sb, op)
        return self.commit_sandbox(sid)

    def add_dimension(self, dimension: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Add a dimension, with its hierarchies, elements, attributes and subsets (a format 1 dimension object)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        definition = self._definition_object(dimension, "dimension", '{"name": "Product", "hierarchies": {"Products": ["All Products", "  Widgets"]}}')
        model = self._model(sandbox)
        name = " ".join(definition["name"].split())
        same = next((n for n, d in model.dimensions.items() if normalise(n) == normalise(name) and not d.deleted), None)
        if same is not None:
            raise ApiError(f"There is already a dimension '{same}'.", [n for n, d in model.dimensions.items() if not d.deleted],
                           "Add elements to it with add_elements, or give the new dimension another name.")
        op = {"op": "add_dimension", "dimension": name, "definition": definition}
        return self._added(sb, op, "Added", "no cube uses it until add_cube names it.", op_id)

    def add_cube(self, cube: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Add an empty cube with its rules (a format 1 cube object)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        definition = self._definition_object(cube, "cube", '{"name": "Sales", "dimensions": ["Product", "Time", "Measure"]}')
        model = self._model(sandbox)
        name = " ".join(definition["name"].split())
        same = next((n for n, c in model.cubes.items() if normalise(n) == normalise(name) and not c.deleted), None)
        if same is not None:
            raise ApiError(f"There is already a cube '{same}'.", [n for n, c in model.cubes.items() if c.kind != "attribute" and not c.deleted],
                           "Give the new cube another name.")
        op = {"op": "add_cube", "cube": name, "definition": definition}
        return self._added(sb, op, "Added", "reads, writes and rules in this sandbox see it.", op_id)

    def add_attribute(self, dimension: object, name: object, kind: object, sandbox: Optional[str] = None,
                      type: Optional[str] = None, op_id: Optional[str] = None, description: Optional[str] = None) -> dict:  # noqa: A002
        """Declare an attribute on a dimension; its values are cells of the dimension's attribute cube.
        description says what it means, for agents and people (the user, Dec 3)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        dim = self._dimension(dimension, sandbox)
        if not isinstance(name, str) or not name.strip():
            raise ApiError("Give the attribute a name.", ["name"], 'Pass name, like "Currency".')
        name = " ".join(name.split())
        existing = dim.live_attributes()  # Dec 5: a deleted attribute gives up its name (_retirements)
        same = next((n for n in existing if normalise(n) == normalise(name)), None)
        if same is not None:
            raise ApiError(f"Dimension '{dim.name}' already has attribute '{same}'.", existing, "Give the new attribute another name.")
        if not isinstance(kind, str):
            raise ApiError("Give the attribute's kind.", ["text", "alias", "numeric", "date"],
                           'Pass kind: "text", "alias", "numeric" (with type, such as "fixed(0)") or "date".')
        if description is not None and not isinstance(description, str):
            raise ApiError(f"description must be text, not {description!r}.", ["description"], 'Write description as a string.')
        definition = {"kind": kind, **({"type": type} if type is not None else {}), **({"description": description} if description else {})}
        op = {"op": "add_attribute", "dimension": dim.name, "attribute": name, "definition": definition}
        return self._added(sb, op, "Added", f"write its values to cube '{attribute_cube_name(dim.name)}' in this sandbox.", op_id)

    def add_elements(self, dimension: object, elements: object, sandbox: Optional[str] = None,
                     under: Optional[str] = None, hierarchy: Optional[str] = None, metadata: Optional[Mapping] = None,
                     after: Optional[str] = None, op_id: Optional[str] = None, move_to: Optional[str] = None,
                     clear: Optional[bool] = None) -> dict:
        """Add elements to a dimension: as outline lines under an existing total, as a new
        hierarchy, or (with neither) as standalone leaves. 8b.2: under a leaf, which becomes a
        total: its inputs move to move_to (one of the new children) or are cleared (clear)."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        dim = self._dimension(dimension, sandbox)
        op = self._add_elements_op(dim, elements, under, hierarchy, metadata, after, move_to, clear)
        before = {normalise(e.name) for e in dim.elements}
        before_model = self._model(sandbox)
        grown = under is not None and dim.has(under) and dim.resolve(under).is_leaf
        result = self._added(sb, op, "Added", "reads and writes in this sandbox see them; new elements list last in definition order.", op_id)
        result["added"] = [e.name for e in self._model(sandbox).dimensions[dim.name].elements if normalise(e.name) not in before]
        if grown:
            self._report_areas(result, before_model, self._model(sandbox), dim.name, [dim.resolve(under).name] + result["added"])
        if op_id:
            sb.ops[op_id] = result
        return result

    def _add_elements_op(self, dim: Dimension, elements: object, under: Optional[str], hierarchy: Optional[str], metadata: Optional[Mapping],
                         after: Optional[str], move_to: Optional[str], clear: Optional[bool]) -> dict:
        """add_elements' checks and its operation (batched adds: a load builds a run of them)."""
        if isinstance(elements, str) or not isinstance(elements, (list, tuple)) or not elements \
                or not all(isinstance(x, str) and x.strip() for x in elements):
            raise ApiError(f"elements must be a list of outline lines, not {elements!r}.", ["elements"],
                           'Write elements like ["Widgets", "  Blue Widgets", "-Returns"]: two spaces per level, a weight prefix where needed.')
        lines = [str(x).rstrip() for x in elements]
        if under is not None and hierarchy is not None:
            raise ApiError("Give under (a total to add to) or hierarchy (a new one), not both.", ["under", "hierarchy"],
                           "Pass under to add below an existing total, hierarchy to add a new outline, or neither for standalone leaves.")
        if after is not None and under is None:
            raise ApiError("after places elements among a total's children, so it needs under.", ["under"],
                           "Pass under as well, or leave after out.")
        names = [outline_name(x) for x in lines]
        if (move_to is not None or clear is not None) and under is None:
            raise ApiError("move_to and clear go with under: a leaf that becomes a total.", ["under"],
                           "Pass under (the leaf), with move_to (a new child for its inputs) or clear: true.")
        if clear is not None and not isinstance(clear, bool):
            raise ApiError(f"clear must be true or false, not {clear!r}.", ["clear"], "Pass clear: true to clear the leaf's inputs.")
        if move_to is not None and clear:
            raise ApiError("Give move_to or clear, not both.", ["move_to", "clear"], "Move the leaf's inputs to a new child, or clear them.")
        if move_to is not None:
            kids = [outline_name(x) for x in lines if outline_depth(x) == 0]
            hit = next((k for k in kids if normalise(k) == normalise(str(move_to))), None)
            if hit is None or any(outline_depth(lines[i + 1]) > 0 for i, x in enumerate(lines[:-1]) if outline_name(x) == hit):
                raise ApiError(f"move_to names '{move_to}', which is not one of the new leaves directly under '{under}'.", kids,
                               "Name one of the new children (a leaf) to hold the inputs.")
            move_to = hit
        if under is not None:
            total = dim.resolve(str(under))
            under = total.name
            if (move_to is not None or clear) and not total.is_leaf:
                raise ApiError(f"'{under}' is a total already; move_to and clear are for a leaf that becomes one.", ["under"],
                               "Leave move_to and clear out when adding to a total.")
            if outline_depth(lines[0]) != 0:
                raise ApiError(f"The first line '{lines[0].strip()}' is indented; lines are relative to '{under}', so its children start at no indent.",
                               [lines[0].strip()], "Indent the total's children by nothing and their own children by two spaces.")
            if after is not None:
                kids = [dim.elements[c].name for c, _ in total.children]
                hit = next((k for k in kids if normalise(k) == normalise(str(after))), None)
                if hit is None:
                    raise ApiError(f"'{after}' is not a child of '{under}' in '{dim.name}'.", kids or ["(no children)"],
                                   f"Name one of the children of '{under}', or leave after out to add at the end.")
                after = hit
        elif hierarchy is not None:
            hierarchy = " ".join(str(hierarchy).split())
            if any(normalise(h) == normalise(hierarchy) for h in dim.hierarchies):
                raise ApiError(f"Dimension '{dim.name}' already has hierarchy '{hierarchy}'.", list(dim.hierarchies),
                               "Add to it with under (one of its totals), or name a new hierarchy.")
        else:
            for x in lines:
                if outline_depth(x) or outline_name(x) != x.strip():
                    raise ApiError("Without under or hierarchy, elements are standalone leaves: give plain names, not an outline.",
                                   ["under", "hierarchy"], "Pass under to add below a total, or hierarchy to add an outline.")
            for n in names:
                if normalise(n) in dim._by_name:
                    raise ApiError(f"Element '{n}' already exists in '{dim.name}'.", [n], "Leave it out; add only new elements.")
        if metadata is not None:
            if not isinstance(metadata, Mapping) or not all(isinstance(v, Mapping) for v in metadata.values()):
                raise ApiError(f"metadata must be an object of element name to metadata, not {metadata!r}.", ["metadata"],
                               'Write metadata like {"Headcount": {"type": "fixed(1)", "unit": "FTE"}}.')
            for n in metadata:
                if normalise(str(n)) not in {normalise(x) for x in names}:
                    raise ApiError(f"metadata names '{n}', which these lines do not list.", names,
                                   "Give metadata only for elements in the lines; set_metadata changes existing ones.")
            metadata = copy.deepcopy(dict(metadata))
        op = {"op": "add_elements", "dimension": dim.name, "under": under, "hierarchy": hierarchy, "elements": lines,
              "metadata": metadata, "after": after}
        if move_to is not None:
            op["move_to"] = move_to
        if clear:
            op["clear"] = True
        return op

    def undo_structure(self, sandbox: Optional[str], steps: int = 1, op_id: Optional[str] = None) -> dict:
        """Take back a sandbox's latest structure changes."""
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        n = len(sb.structure)
        if not n:
            raise ApiError(f"Sandbox '{sb.id}' has no structure changes to undo.", None, "diff_sandbox lists a sandbox's structure changes.")
        if isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= n:
            raise ApiError(f"steps must be 1 to {n}, the sandbox's structure changes, not {steps!r}.", [str(i) for i in range(1, n + 1)],
                           "Pass how many of the latest structure changes to take back.")
        undone = sb.structure[-steps:]
        keep = [{k: v for k, v in o.items() if k != "was"} for o in sb.structure[:-steps]]
        own = self._needs_model(sb.structure)
        model = self._model(sandbox)
        dropped = self._restructure(sb, None, keep, force_model=own)
        sb.validated = None
        result = {"context": self._context(None, sandbox), "undone": undone, "structure_changes": len(sb.structure),
                  "note": f"Took back {steps} structure change{'s' if steps != 1 else ''} in sandbox {sb.id}."}
        if dropped:
            result["writes_dropped"] = [{"cube": k[0], "cell": model.cube(k[0]).names(k[1])} for k in dropped[:MAX_ROWS]]
            result["note"] += (f" {len(dropped)} write{'s' if len(dropped) != 1 else ''} to elements or cubes those changes added "
                               f"{'were' if len(dropped) != 1 else 'was'} dropped.")
        if op_id:
            sb.ops[op_id] = result
        return result

    def apply_model_document(self, document: object, sandbox: Optional[str] = None, op_id: Optional[str] = None) -> dict:
        """Make a sandbox's structure the whole model document given (8a.4b): the difference from
        the sandbox's document, as the structure operations that make it, all or nothing."""
        import json

        from .export import export_api, export_model
        sb, replayed = self._structure_args(sandbox, op_id)
        if replayed:
            return replayed
        if self.document is None:
            raise self._no_document()
        if not isinstance(document, Mapping):
            raise ApiError("document must be a model document object.", ["document"],
                           "Pass the document describe_model returns with document: true, with your changes made in it.")
        if document.get("format") != self.document.get("format"):
            base = json.dumps(self.document.get("format"))
            raise ApiError(f"The document's format is {json.dumps(document.get('format'))}; this model's document has format {base}.", ["format"],
                           f'Keep "format": {base}, as describe_model with document: true shows it.')
        want = without_null_labels(dict(document))
        changes = structure_changes(self.model, Model.from_dict(want))
        if changes:
            n = len(changes)
            raise StructureError(f"This changes {n} thing{'s' if n != 1 else ''} the committed data depends on; only additions are allowed for now.",
                                 changes, "Add new elements, totals, hierarchies, attributes, dimensions and cubes beside the existing ones. "
                                          "Moves, deletes, renames and type changes come with 8b.")
        ledger = ledger_of_model(self.model)
        target = Model.from_dict(want, ledger)
        have = self._sandbox_document(sb)
        ops = document_ops(have, want, export_api(Model.from_dict(have, ledger)), export_api(target))
        kept = [{k: v for k, v in o.items() if k != "was"} for o in sb.structure]
        made = Model.from_dict(document_with(self.document, kept + ops), ledger)
        differ = export_differences((export_api(made), export_model(made)), (export_api(target), export_model(target)))
        if differ:
            n = len(differ)
            raise StructureError(f"{n} part{'s' if n != 1 else ''} of the document cannot be made as additions to sandbox {sb.id}'s structure.",
                                 differ[:10], "Keep those as describe_model with document: true shows them. New elements go under an existing "
                                              "total after an existing child, in a new hierarchy, or alone; aliases are only added; "
                                              "undo_structure takes back this sandbox's own changes. Reordering, regrouping and removing come with 8b.")
        if not ops:
            result = {"context": self._context(None, sandbox), "changes": [],
                      "note": f"The document is sandbox {sb.id}'s structure already; nothing changed."}
        else:
            self._restructure(sb, None, kept + ops)
            sb.validated = None
            n = len(ops)
            result = {"context": self._context(None, sandbox), "changes": sb.structure[len(kept):],
                      "note": f"Applied in sandbox {sb.id} as {n} structure change{'s' if n != 1 else ''}: reads and writes in this sandbox "
                              "see them, undo_structure takes them back one at a time, and commit_sandbox makes them part of the model."}
        if op_id:
            sb.ops[op_id] = result
        return result

    def discard_sandbox(self, sandbox: str) -> dict:
        sb = self._sandbox(sandbox)
        del self.sandboxes[sandbox]
        return {"context": self._context(None, None), "discarded": sandbox, "writes_dropped": _own_writes(sb)}

    # ----- 12. explain_cell ---------------------------------------------------------------
    def explain_cell(self, cube: str, cell: Mapping[str, str], sandbox: Optional[str] = None, trace: bool = False) -> dict:
        model = self._model(sandbox)
        c = self._cube(cube, sandbox)
        coord = self._coord(c, cell)
        levels = cube_levels(c.dims, c.name)  # security step 3: what the caller may not read is counted, never named or valued
        if levels is not None and cell_level(levels, coord) == 0:
            raise ApiError(f"You may not read cell {_label(c, coord)}.", None, UNREAD_SUGGESTION)
        engine = self._engine(sandbox)
        data = engine.input_cells()
        evaluator = Evaluator(model, data)
        explained = evaluator.explain(c.name, c.names(coord), None if levels is None else (lambda k: cell_level(levels, k) == 0))
        if trace:
            steps, end = evaluator.trace(c.name, c.names(coord), TRACE_STEPS)
            explained.update(trace=steps, trace_end=end)
        explained = _json_values(explained)
        if VIEWER.get() is not None:
            self._redact_explain(model, c, explained)
        history = [{"version": e["version"], "sandbox": e["sandbox"], "op_id": e["op_id"], "old": _out(e["old"]), "new": _out(e["new"]),
                    "by": self.authors.get(e["version"])}
                   for e in self.history.get((c.name, coord), [])]
        if sandbox and (c.name, coord) in self._sandbox(sandbox).writes:
            w = self._sandbox(sandbox).writes[(c.name, coord)]
            history.append({"sandbox": sandbox, "op_id": w.op_id, "new": _out(w.value), "committed": False})
        explained.pop("cube", None)
        if "top_contributors" in explained:
            explained = _with_fixed(explained, "top_contributors")
        if levels is not None and cell_level(levels, coord) == 1:  # step 4d: why it is read only, as a refused write says
            explained["access"] = "read"
            explained["read_only_because"] = self._read_only_reason(coord, levels)
        result = {"context": self._context(c, sandbox), **explained, "history": history}
        pattern = (self._sandbox(sandbox).patterns if sandbox else self.patterns).get((c.name, coord))
        if pattern:
            result["last_spread"] = {
                "method": pattern["method"], "op_id": pattern["op_id"], "leaf_cells": len(pattern["shares"]),
                **({"shape_from": pattern["shape_from"]} if "shape_from" in pattern else {}),
                **({"version": pattern["version"]} if "version" in pattern else {"committed": False}),
                "note": "write_cells with spread='last_pattern' repeats this pattern.",
            }
        return result

    def _hidden_cell(self, model: Model, cube_name: object, names: object) -> bool:
        """Whether a cell an answer names (a cube's name and its {dimension: element} names, maybe
        only some dimensions) holds an element the caller cannot see, or is a cell it may not read."""
        cube = model.cubes.get(cube_name) if isinstance(cube_name, str) else None
        if cube is None or not isinstance(names, Mapping):
            return False
        coord: Optional[List[int]] = []
        for d in cube.dims:
            n = names.get(d.name)
            if not isinstance(n, str) or not d.has(n):
                coord = None
                continue
            e = d.resolve(n).id
            if not sees(d, e):
                return True
            if coord is not None:
                coord.append(e)
        levels = cube_levels(cube.dims, cube.name)
        return coord is not None and levels is not None and cell_level(levels, tuple(coord)) == 0

    def _redact_explain(self, model: Model, c: Cube, explained: dict) -> None:
        """explain_cell for a caller limited by grants (security step 3): a rule's inputs it may
        not read are counted, and the rule's text and formula are not shown when it reads such a
        cell or names an element the caller cannot see; a trace through such cells is not shown."""
        if explained.get("source") == "rule":
            rule = next(r for r in c.rules if r.name == explained["rule"])
            named = _rule_hidden(c, rule)
            shown = [i for i in explained["inputs"] if not self._hidden_cell(model, i.get("cube"), i.get("cell"))]
            unread = len(explained["inputs"]) - len(shown)
            if unread or named:
                for key in ("rule_text", "rule_description", "formula"):
                    explained.pop(key, None)
                explained["inputs"] = shown
                if unread:
                    explained["inputs_you_cannot_read"] = unread
                explained["rule_note"] = RULE_HIDDEN
        if "trace" in explained and _names_hidden(lambda cube, cell: self._hidden_cell(model, cube, cell), [explained["trace"], explained.get("trace_end")]):
            explained.pop("trace")
            explained.pop("trace_end", None)
            explained["trace_note"] = TRACE_HIDDEN

    # ----- 13. drill_through --------------------------------------------------------------
    def drill_through(self, cube: str, cell: Mapping[str, str], sandbox: Optional[str] = None, limit: int = 50) -> dict:
        c = self._cube(cube, sandbox)
        coord = self._coord(c, cell)
        engine = self._engine(sandbox)
        limit = max(1, min(int(limit), MAX_ROWS))
        weights = [dim.leaves_under(e) for dim, e in zip(c.dims, coord)]
        levels = cube_levels(c.dims, c.name)  # security step 3: inputs the caller may not read are counted only
        if levels is not None and cell_level(levels, coord) == 0:
            raise ApiError(f"You may not read cell {_label(c, coord)}.", None, UNREAD_SUGGESTION)
        rows, unread = [], 0
        for k in _shown_inputs(engine, c):
            if all(k[p] in w for p, w in enumerate(weights)):
                if levels is not None and cell_level(levels, k) == 0:
                    unread += 1
                    continue
                v = engine.leaf[c.name][k]
                rows.append((_size(v), k, v, _prod(weights[p][k[p]] for p in range(len(k)))))
        rows.sort(key=lambda r: (-r[0], r[1]))
        result = {"context": self._context(c, sandbox), "cell": c.names(coord), "input_cells": len(rows) + unread,
                  **({"input_cells_you_cannot_read": unread} if unread else {}),
                  "rows": [{"cell": c.names(k), "value": _out(v), "weight": weight_text(w)} for _, k, v, w in rows[:limit]],
                  "note": "Stage 1 has no transaction store; these are the input leaf cells under this cell, largest first."}
        result = _with_fixed(result, "rows")
        if len(rows) > limit:
            result["truncated"] = f"{len(rows)} input cells, showing {limit}. Narrow the cell or raise limit (up to {MAX_ROWS})."
        return result


def _rule_definition(rule: object) -> object:
    """A rule as save_rule takes it: a string, or an object with "rule" and an optional "description"."""
    if isinstance(rule, str):
        return rule
    if isinstance(rule, dict) and isinstance(rule.get("rule"), str):
        return dict(rule)
    raise ApiError(f"A rule is a string or an object with a 'rule' string, not {rule!r}.", ["rule"],
                   'Write rule like "rule margin for all: [Margin] = [Revenue] - [Costs]", or {"rule": "...", "description": "..."}.')


def _definition(op: dict) -> object:
    """What an operation sets: a subset's or rule's definition, or the labels set."""
    return op.get("set") if op["op"] == "set_metadata" else op.get("definition")


def _collect(obj, seen: dict) -> None:
    """Every object reachable from obj, by id, as a deepcopy memo that maps each to itself."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if id(o) in seen or isinstance(o, (str, int, float, bool, bytes, Decimal, type(None))):
            continue
        seen[id(o)] = o
        if isinstance(o, dict):
            stack.extend(o.keys())
            stack.extend(o.values())
        elif isinstance(o, (list, tuple, set, frozenset)):
            stack.extend(o)
        elif hasattr(o, "__dict__"):
            stack.extend(vars(o).values())
        elif hasattr(o, "__slots__"):
            stack.extend(getattr(o, s) for s in o.__slots__ if hasattr(o, s))


def _largest_remainder(new: Dict[Coord, Decimal], total: Decimal, quantum: Decimal, factor) -> Dict[Coord, Decimal]:
    """Round an allocation to the cell type so it weighs exactly to the total, keeping its shape:
    each cell is rounded down (in units of the quantum, after its weight of +1 or -1), and the
    units left over go one each to the cells with the largest fractional parts, ties by key."""
    units = {k: factor(k) * v / quantum for k, v in new.items()}
    floors = {k: u.to_integral_value(rounding=ROUND_FLOOR) for k, u in units.items()}
    target = (total / quantum).to_integral_value()
    left = int(target - sum(floors.values()))
    order = sorted(units, key=lambda k: (-(units[k] - floors[k]), k))
    for k in order[:max(0, min(left, len(order)))]:
        floors[k] += 1
    out = {k: factor(k) * f * quantum for k, f in floors.items()}
    residual = total - sum(factor(k) * v for k, v in out.items())
    if residual and out:  # only from precision limits far beyond any cell type
        k = max(out, key=lambda x: (abs(out[x]), x))
        out[k] += residual * factor(k)
    return out


def _outline(dim: Dimension, root: int) -> List[str]:
    """A hierarchy as an indented outline, in the model file's notation ('-' for weight -1, '~' for 0)."""
    lines: List[str] = []

    def walk(eid: int, depth: int, weight) -> None:
        prefix = {1: "", -1: "-", 0: "~"}.get(weight) if isinstance(weight, int) else None
        lines.append("  " * depth + (f"*{weight_text(weight)} " if prefix is None else prefix) + dim.elements[eid].name)
        for child, w in dim.elements[eid].children:
            walk(child, depth + 1, w)

    walk(root, 0, 1)
    return lines


def _seen_outlines(dim: Dimension, tops: Mapping[str, int]) -> Dict[str, List[str]]:
    """describe_model's outlines as a limited caller sees them (grants.seen_outline): a hierarchy
    whose top is hidden is not named; each of its readable tops gives an outline of its own."""
    def text(depth: int, eid: int, w) -> str:
        prefix = {1: "", -1: "-", 0: "~"}.get(w) if isinstance(w, int) else None
        return "  " * depth + (f"*{weight_text(w)} " if prefix is None else prefix) + dim.elements[eid].name

    out: Dict[str, List[str]] = {}
    for h, root in tops.items():
        lines = seen_outline(dim, root)
        if sees(dim, root):
            out[h] = [text(*x) for x in lines]
            continue
        current: List[str] = []
        for depth, eid, w in lines:
            if depth == 0:
                current = out.setdefault(dim.elements[eid].name, [])
            current.append(text(depth, eid, w))
    return out


def _tops(dim: Dimension) -> Dict[str, int]:
    """Named hierarchies, then each other root under its own name: what describe_model outlines."""
    tops = dict(dim.hierarchies)
    named = set(tops.values())
    for r in dim.roots:
        if r not in named and dim.elements[r].name not in tops:
            tops[dim.elements[r].name] = r
    return tops


def _descendants(dim: Dimension, root: int) -> List[int]:
    out = [root]
    for child, _ in dim.elements[root].children:
        out.extend(_descendants(dim, child))
    return out


def _spread_total(c: Cube, coord: Coord, value) -> Optional[Decimal]:
    """The number a 'set' or 'add' spread puts onto a total. Empty (None or blank), as on a leaf,
    clears: it spreads zero, so 'set' clears every input under the total and 'add' changes nothing."""
    if value is None or str(value).strip() == "":
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        number = None
    if number is None or not number.is_finite():
        raise DataError(f"Cell {_label(c, coord)} is a total, and the value {value!r} to spread onto it is not a number.",
                        suggestion='Write a number such as "1250.00", or "" to clear every input under the total.')
    return number


def _label(cube: Cube, coord: Coord) -> str:
    return ", ".join(f"{d}={e}" for d, e in cube.names(coord).items())


def _check_aliases(c: Cube, values) -> None:
    problem = c.dims[0].alias_problem({k: v for k, v in values.items() if v is not None})
    if problem:
        raise DataError(problem[0], suggestion=problem[1])


def _check_text_write(c: Cube, coord: Coord, mode: str, spread: Optional[str]) -> None:
    """Text cells take mode 'set' on leaf cells only: text does not add, scale or spread."""
    if not c.is_leaf_coord(coord):
        raise ApiError(f"Cell {_label(c, coord)} is a text total; text does not consolidate, so totals cannot be written or spread.",
                       None, "Write the text to leaf cells, one per cell.")
    if mode != "set":
        raise ApiError(f"Cell {_label(c, coord)} holds text, which cannot take mode '{mode}'.", ["set"],
                       "Use mode 'set' with the full text; read the cell first to append to what is there.")


def _check_storable(engine: IncrementalEngine) -> None:
    """Every fixed rule result must be storable: at most 18 digits at its store scale, the limit
    inputs have (Cube.check_input). A write that breaks this is refused and undone.

    The error names one such cell: the one whose rule comes first in rule order (the global
    rank), then the first by coordinate. That is the cell an engine recomputing in rank order
    meets first, and the cells it reads are all storable. The error gives the rule, the cell and
    the values it reads."""
    first = None
    for name, cube in engine.model.cubes.items():
        inputs = engine.inputs[name]
        for coord, v in engine.leaf[name].items():
            if v is None or coord in inputs:
                continue
            t = cube.cell_type(coord)
            if t.kind == "fixed" and abs(v).scaleb(max(t.scale, MIN_STORE_SCALE)) >= 10 ** STORE_DIGITS:
                rule = engine._winning(cube, coord)
                key = (engine.rank[(name, rule.name)], coord)
                if first is None or key < first[0]:
                    first = (key, cube, coord, rule)
    if first is not None:
        _, cube, coord, rule = first
        raise DataError(_too_large(cube, coord, rule, str(cube.cell_type(coord)), _reads(engine, cube, coord, rule)),
                        suggestion=TOO_LARGE_SUGGESTION)


TRACE_STEPS = 50  # explain_cell's trace follows at most this many cells
RULE_WARNING_EXAMPLES = 3  # examples per rule in rule_warnings
RULE_CHECK = "stored rule cells the sandbox leaves empty through an empty divisor or lookup (rule_warnings; they do not stop a commit)"


def _cube_names(model: Model) -> List[str]:
    """The cubes a tool can name: not the internal companions of rules that stet (4b.2c)."""
    return [n for n, c in model.cubes.items() if c.kind != "input" and not c.deleted]


def _seen_cube_names(model: Model) -> List[str]:
    """The cubes the call's caller can name: not those a hidden dimension keeps from it (step 5a),
    nor those its roles give no read on (security review)."""
    return [n for n, c in model.cubes.items() if c.kind != "input" and not c.deleted and not hides_cube(c) and reads_cube(c)]


def _shown_inputs(engine: IncrementalEngine, c: Cube) -> List[Coord]:
    """The cube's input cells as they show: those no rule calculates, and those held under a rule
    where it stets (4b.2c), which are ordinary inputs there. Inputs held where the rule calculates
    stay hidden. Copies, exports and drill-through read these."""
    held = [k for k in engine.inputs.get(input_cube_name(c.name), ()) if engine.stets_at(c.name, k) is not None]
    return sorted(set(engine.inputs[c.name]).union(held))


def _check_stetted(engine: IncrementalEngine, c: Cube, planned: Mapping[Coord, object]) -> None:
    """A cell a rule with stet calculates takes input only where the rule stets, once the whole
    write is applied (4b.2c): elsewhere the rule calculates it. Clearing a held input is
    always allowed: the rule then calculates the cell."""
    for coord, value in planned.items():
        if value is None:
            continue
        rule = engine.model.held_rule(c, coord)
        if rule is not None and engine.stets_at(c.name, coord) is None:
            raise ApiError(f"Cell {_label(c, coord)} is calculated by rule '{rule.name}' here; the rule stets, and takes "
                           "input, only where its condition leads to stet.",
                           [rule.text], "Write a cell where the rule stets, or change what its condition reads first.")


def _untied_pools(engine: IncrementalEngine, model: Model) -> Dict[Tuple[str, str], Dict[Tuple[str, Coord], tuple]]:
    """allocate rules (docs/allocations.md): per rule, each pool whose parts do not sum to it,
    keyed by (pool cube, cell): (names, value, sum of its parts). The pools looked at are those
    the parts read, and the leaf input cells of the pool's cube in the rule's area: the
    reference's fixed elements, and elements the target names on the dimensions it shares."""
    from .functions import is_allocate
    out: Dict[Tuple[str, str], Dict[Tuple[str, Coord], tuple]] = {}
    with localcontext(DECIMAL_CONTEXT):
        for cube in model.cubes.values():
            for rule in cube.rules:
                if not is_allocate(rule.expr):
                    continue
                pool = rule.expr.args[0]
                pc = pool.cube
                parts: Dict[Coord, Decimal] = {}
                scales: Dict[Coord, int] = {}  # the parts' places: a pool ties out to its value rounded there
                for c in engine.rule_cells.get((cube.name, rule.name), ()):
                    at = engine._ref_target(pool, c)
                    if at is not None:
                        parts[at] = parts.get(at, Decimal(0)) + (engine.leaf[cube.name].get(c) or Decimal(0))
                        scales[at] = max(scales.get(at, 0), cube.cell_type(c).scale)
                if pool.same_cube:
                    shared = {p: p for p in range(len(cube.dims)) if p not in pool.overrides}
                else:
                    shared = {theirs: mine for theirs, mine in pool.shared}
                def in_area(k: Coord) -> bool:
                    for pos, eid in pool.overrides.items():
                        if k[pos] != eid:
                            return False
                    for theirs, mine in shared.items():
                        if mine in rule.target_sets and k[theirs] not in rule.target_sets[mine]:
                            return False
                    return True
                pools = {k for k in engine.leaf[pc.name] if pc.is_leaf_coord(k) and in_area(k)} | set(parts)
                found = {}
                for k in pools:
                    value = engine._read(pc, k)
                    if value is None or not isinstance(value, Decimal):
                        continue
                    allocated = parts.get(k, Decimal(0))
                    target = value.quantize(Decimal(1).scaleb(-scales[k]), rounding=ROUND_HALF_EVEN) if k in scales else value
                    if allocated != target:
                        found[(pc.name, k)] = (pc.names(k), value, allocated)
                if found:
                    out[(cube.name, rule.name)] = found
    return out


def _exists_empty(engine: IncrementalEngine, cube: Cube, coord: Coord) -> bool:
    """A leaf rule cell that exists (its rule's condition holds) but is empty."""
    rule = engine._winning(cube, coord)
    if rule is None or coord in engine.leaf[cube.name] or coord not in engine.rule_cells.get((cube.name, rule.name), ()):
        return False
    if engine.stets_at(cube.name, coord) is not None:
        return False  # an input cell there (4b.2c)
    with localcontext(DECIMAL_CONTEXT):
        return rule_condition(rule.expr, lambda r: engine._read(r.cube, engine._ref_target(r, coord)) is not None) is not False

TOO_LARGE_SUGGESTION = ("Check the values written: the rule multiplies or divides them into a result no fixed type can hold. "
                        "Write smaller values, or store the measures in a larger unit.")


def _reads(engine: IncrementalEngine, cube: Cube, coord: Coord, rule) -> List[Tuple[Cube, Coord, object]]:
    """The cells a rule cell reads, in the rule's reference order, each once, with its value."""
    out, seen = [], set()
    for ref in rule.refs:
        other = cube if ref.same_cube else ref.cube
        cell = engine._ref_target(ref, coord)
        if cell is None or (other.name, cell) in seen:  # a lookup naming no element reads nothing (4b.3a)
            continue
        seen.add((other.name, cell))
        out.append((other, cell, engine.value(other.name, cell)))
    return out


def _too_large(cube: Cube, coord: Coord, rule, type_name: str, reads) -> str:
    from .evaluator import _shown
    read = "; ".join(f"{c.name} {_label(c, k)} = {_shown(_out(v))}" for c, k, v in reads)
    return (f"These values would make rule '{rule.name}' of cube '{cube.name}' too large to store at {_label(cube, coord)}: "
            f"more than 18 digits at its type's scale ({type_name}). It reads {read}.")


def _prod(xs) -> int:
    out = 1
    for x in xs:
        out *= x
    return out


def _json_values(obj):
    if isinstance(obj, dict):
        return {k: _json_values(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_values(v) for v in obj]
    return _out(obj)


OPERATIONS = [
    "describe_model", "search_elements", "list_functions", "read_slice", "read_cells", "create_sandbox", "write_cells", "diff_sandbox",
    "refresh_sandbox", "validate_sandbox", "commit_sandbox", "discard_sandbox", "explain_cell", "drill_through",
]
STRUCTURE_OPERATIONS = ["save_subset", "save_grant", "save_rights", "check_rights", "save_rule", "set_metadata", "add_elements", "add_dimension", "add_attribute", "add_cube", "restructure_cube", "rename", "move_element", "delete_element", "delete_cube", "delete_dimension", "delete_attribute", "save_link", "delete_link", "load_dimension", "apply_model_document", "undo_structure"]  # model building (stage plan 8a), always in a sandbox
DATA_OPERATIONS = ["export", "load_cube", "load_data"]  # files from the import folder, committed in one step (stage plan 8a.6)


def _parallel_leaves(dim, source: int, target: int, what: str = "shape_from") -> Dict[int, int]:
    """Map the leaves under source onto the leaves under target, which must have the same
    outline (the same number of children at every level, with the same weights)."""
    a, b = dim.elements[source], dim.elements[target]
    if not a.children and not b.children:
        return {source: target}
    if bool(a.children) != bool(b.children) or len(a.children) != len(b.children) \
            or [w for _, w in a.children] != [w for _, w in b.children]:
        raise ApiError(f"{what} cannot map '{a.name}' onto '{b.name}' in '{dim.name}': their outlines differ.", None,
                       f"Swap elements with the same shape (a leaf for a leaf, or a year for a year), "
                       f"or split the write so each part matches.")
    result: Dict[int, int] = {}
    for (x, _), (y, _) in zip(a.children, b.children):
        result.update(_parallel_leaves(dim, x, y, what))
    return result


def _scaled(current: Decimal, factor, numeric) -> Decimal:
    """current x factor, rounded half-even to the cell type's decimals (mode 'scale')."""
    try:
        f = Decimal(str(factor))
    except InvalidOperation:
        raise ApiError(f"Scale factor {factor!r} is not a number.", None, 'Give a factor such as "0.97" for a 3% cut.')
    if not f.is_finite():
        raise ApiError(f"Scale factor {factor!r} is not a finite number.", None, 'Give a factor such as "0.97".')
    value = current * f
    if getattr(numeric, "kind", None) == "fixed":
        value = value.quantize(Decimal(1).scaleb(-numeric.scale), ROUND_HALF_EVEN)
    return value
