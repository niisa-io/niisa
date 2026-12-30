# SPDX-License-Identifier: AGPL-3.0-only
"""Model definition: dimensions, hierarchies, elements, numeric types and cubes.

A model is loaded from a JSON document (see docs/reference-foundation.md for the format).
Everything internal refers to integer element IDs; names and aliases are labels.

A dimension is a weighted graph: an element can sit under any number of
consolidations, in different hierarchies or in the same one at different levels, and a
dimension can have any number of roots. Only cycles, and a child listed twice under the same
parent, are refused. Weights are exact: integers, decimals ("0.001") or fractions ("1/24").
"""

from __future__ import annotations

import copy

import json
import re
from dataclasses import dataclass, field

from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from fractions import Fraction

from .errors import DataError, ModelError, closest
from .formats import FORMAT_OPTIONS, FORMAT_SUGGESTION, format_problem

Coord = Tuple[int, ...]
Weight = "int | Fraction"  # exact; an int whenever the weight is whole


def parse_weight(spec: object, where: str) -> "int | Fraction":
    """An exact weight from 1, -1, 0.001, "0.001" or "1/24"."""
    try:
        if isinstance(spec, bool):
            raise ValueError
        if isinstance(spec, float):
            spec = repr(spec)
        w = Fraction(str(spec).strip()) if not isinstance(spec, int) else Fraction(spec)
    except (ValueError, ZeroDivisionError):
        raise ModelError(f"Weight {spec!r} for {where} is not a number.",
                         ["1", "-1", "0", "0.5", "1/24"], "Give an integer, a decimal or a fraction such as 1/24.")
    return int(w) if w.denominator == 1 else w


def weight_text(w: "int | Fraction") -> "int | str":
    """A weight for output: an int when whole, else an exact decimal string, else a fraction."""
    if isinstance(w, int) or w.denominator == 1:
        return int(w)
    d = w.denominator
    for p in (2, 5):
        while d % p == 0:
            d //= p
    if d == 1:
        return str(Decimal(w.numerator) / Decimal(w.denominator))
    return f"{w.numerator}/{w.denominator}"


def normalise(name: str) -> str:
    """Names are compared case-insensitively with whitespace collapsed."""
    return " ".join(name.split()).lower()


# Names niisa generates start with '#_', and no model may declare one: the prefix
# reads the same in every language and cannot clash with a name a person chose.
SYSTEM_PREFIX = "#_"


def is_system_name(name: str) -> bool:
    return normalise(name).startswith(SYSTEM_PREFIX)


def attribute_cube_name(dimension: str) -> str:
    """The cube holding a dimension's attributes: '#_Entity'."""
    return f"{SYSTEM_PREFIX}{dimension}"


def input_cube_name(cube: str) -> str:
    """The companion cube holding the inputs under a cube's rule cells that stet (4b.2c):
    '#_input_Sales'. Internal: no tool lists it, and writes reach it through the cube."""
    return f"{SYSTEM_PREFIX}input_{cube}"


def attribute_dimension_name(dimension: str) -> str:
    """The dimension listing a dimension's attributes: '#_Entity_'."""
    return f"{SYSTEM_PREFIX}{dimension}_"


RESERVED_SUGGESTION = ("Choose a name that does not start with '#_'. A dimension's attributes are generated as cube "
                       "'#_<Dimension>' over the dimension and '#_<Dimension>_'.")


# Fixed values are stored as 64-bit integers at their store scale (the type's scale, at least 2):
# at most 18 digits there, so every stored value fits with room for sums.
MIN_STORE_SCALE = 2
STORE_DIGITS = 18
# Fixed types go up to 12 places, so every fixed type holds values up to at least a million.
MAX_SCALE = 12
# Text cells hold at most this many bytes of UTF-8; longer text waits for the blob store.
MAX_TEXT_BYTES = 65_536


@dataclass(frozen=True)
class NumericType:
    """A cell type: fixed-point decimal with a scale (currency, quantities), floating point
    (ratios), or text (comments, codes, statuses). The name stays NumericType for history; text
    is the one kind that is not a number. Text cells hold input only: they never consolidate,
    and rules neither read nor calculate them."""

    kind: str  # "fixed", "float" or "text"
    scale: int = 2

    @staticmethod
    def parse(spec: str) -> "NumericType":
        text = spec.strip().lower()
        if text == "float":
            return NumericType("float", 0)
        if text == "text":
            return NumericType("text", 0)
        if text == "fixed":
            return NumericType("fixed", 2)
        match = re.fullmatch(r"fixed\((\d+)\)", text)
        if match and int(match.group(1)) <= MAX_SCALE:
            return NumericType("fixed", int(match.group(1)))
        raise ModelError(
            f"Unknown numeric type '{spec}'.",
            ["fixed", "fixed(0)", "fixed(2)", "fixed(6)", "float", "text"],
            f"Use fixed(n) for currency, rates and quantities (n from 0 to {MAX_SCALE}), float for ratios and text for comments or codes.",
        )

    def __str__(self) -> str:
        return self.kind if self.kind in ("float", "text") else f"fixed({self.scale})"


DEFAULT_TYPE = NumericType("fixed", 2)


@dataclass
class Element:
    id: int
    name: str
    dimension: str
    description: str = ""
    unit: Optional[str] = None
    numeric_type: Optional[NumericType] = None
    format: Optional[str] = None  # display format (docs/display-formats.md); None: the cube's, then the type's
    aliases: List[str] = field(default_factory=list)
    attributes: Dict[str, object] = field(default_factory=dict)
    hierarchy: Optional[str] = None  # consolidated elements: the first hierarchy that lists them
    children: List[Tuple[int, "int | Fraction"]] = field(default_factory=list)  # (child id, weight)
    parents: List[Tuple[int, "int | Fraction"]] = field(default_factory=list)  # (parent id, weight), in definition order
    deleted: bool = False  # 8b: a deleted element keeps its id (the ledger's) and nothing else; no name reaches it

    @property
    def is_leaf(self) -> bool:
        return not self.children

    def __setstate__(self, state: dict) -> None:
        # Saved states from before graph dimensions keep parents as {hierarchy: (parent, weight)}.
        if isinstance(state.get("parents"), dict):
            state["parents"] = list(state["parents"].values())
        self.__dict__.update(state)


def wmul(value: Decimal, weight) -> "Decimal | Fraction":
    """value x an exact weight: a Decimal for whole weights, else an exact Fraction."""
    return value * weight if isinstance(weight, int) else Fraction(value) * weight


def wadd(a, b) -> "Decimal | Fraction":
    """a + b where either may be an exact Fraction (Decimal and Fraction do not mix in Python)."""
    if isinstance(a, Fraction) or isinstance(b, Fraction):
        return Fraction(a) + Fraction(b)
    return a + b


def _whole(w):
    """An exact weight as an int when whole."""
    return int(w) if isinstance(w, Fraction) and w.denominator == 1 else w


def outline_dimension(spec: Mapping[str, object]) -> "Dimension":
    """A dimension's elements and outline from its document entry alone (no metadata, attributes
    or checks): enough to tell leaves from totals (Dec 6, G4)."""
    dim = Dimension(str(spec["name"]), "")
    for hierarchy, outline in (spec.get("hierarchies") or {}).items():  # type: ignore[union-attr]
        dim.add_hierarchy(hierarchy, outline)
    dim.add_consolidations(spec.get("consolidations") or {})  # type: ignore[arg-type]
    for name in spec.get("elements") or {}:  # type: ignore[union-attr]
        dim._get_or_add(str(name))
    dim.delete_names(list(spec.get("deleted_elements") or []))  # type: ignore[call-overload]
    return dim


class Dimension:
    def __init__(self, name: str, description: str = "") -> None:
        self.name = name
        self.description = description
        self.elements: List[Element] = []
        self.hierarchies: Dict[str, int] = {}  # hierarchy name -> root element id
        self._by_name: Dict[str, int] = {}
        self._deleted: Dict[str, int] = {}  # 8b: deleted elements' ids, by normalised name (not in _by_name)
        self.default: Optional[int] = None  # the element a cell stands for when it leaves this dimension out
        self.display_alias: Optional[str] = None  # an alias attribute shown in place of names in explanations
        # Dec 8 (the second agent trial): the last element whose data is complete, such as a
        # time dimension's last closed month; later elements (by element id) may be partial.
        self.closed_through: Optional[int] = None
        self._ancestors: Optional[Dict[int, Dict[int, int]]] = None
        self._cache_leaves: Dict[int, Dict[int, int]] = {}
        self._cache_leafset: Dict[int, FrozenSet[int]] = {}
        self._cache_desc: Dict[int, FrozenSet[int]] = {}
        # Declared attributes, in declaration order: name -> (kind, cell type). Empty: the
        # elements' "attributes" are free-form metadata, as before attributes were typed.
        self.attribute_defs: Dict[str, Tuple[str, "NumericType"]] = {}
        # Committed values of alias attributes: normalised value -> element id, and per element
        # {attribute: value}. Names resolve to elements through these after element names.
        self.attr_aliases: Dict[str, int] = {}
        self.alias_values: Dict[int, Dict[str, str]] = {}
        # Subsets by name: the standard ones, then the model's (subsets.Subset), set at load.
        self.subsets: Dict[str, object] = {}
        self.deleted = False  # 8b: a deleted dimension keeps its id and attribute values; no name reaches it
        self.attr_deleted: set = set()  # 8b: deleted attributes (normalised): declared still, so ids stay; no name reaches them
        self.attr_descriptions: Dict[str, str] = {}  # attribute name -> what it means (the user, Dec 3)

    def __setstate__(self, state: dict) -> None:
        state.pop("_appears", None)  # saved states from before graph dimensions
        state.setdefault("default", None)
        state.setdefault("display_alias", None)
        state.setdefault("closed_through", None)
        state.setdefault("attribute_defs", {})
        state.setdefault("attr_descriptions", {})
        state.setdefault("attr_aliases", {})
        state.setdefault("alias_values", {})
        state.setdefault("subsets", {})
        state.setdefault("_deleted", {})
        state.setdefault("deleted", False)
        state.setdefault("attr_deleted", set())
        self.__dict__.update(state)

    # ----- construction -------------------------------------------------
    def _get_or_add(self, name: str) -> Element:
        key = normalise(name)
        if key in self._by_name:
            return self.elements[self._by_name[key]]
        element = Element(id=len(self.elements), name=" ".join(name.split()), dimension=self.name)
        self.elements.append(element)
        self._by_name[key] = element.id
        return element

    def add_hierarchy(self, hierarchy: str, outline: List[str]) -> None:
        """Parse an indented outline. Two spaces per level; a name may carry a weight prefix:
        '-' for -1, '~' for 0, '+' for 1, or '*w ' for any weight w ('*0.5 Name', '*1/24 Name').
        A consolidated element listed again (in this or another hierarchy) either repeats its
        children exactly or lists none."""
        if hierarchy in self.hierarchies:
            raise ModelError(f"Dimension '{self.name}' defines hierarchy '{hierarchy}' twice.")
        lines = [line for line in outline if line.strip()]
        if not lines:
            raise ModelError(f"Hierarchy '{hierarchy}' in dimension '{self.name}' is empty.")
        stack: List[Tuple[int, Element]] = []  # (depth, element)
        listed: Dict[int, List[Tuple[int, object]]] = {}  # consolidated element -> children as listed here
        for raw in lines:
            indent = len(raw) - len(raw.lstrip(" "))
            if indent % 2:
                raise ModelError(
                    f"Line '{raw.strip()}' in hierarchy '{hierarchy}' of '{self.name}' is indented by an odd number of spaces.",
                    suggestion="Indent each level by exactly two spaces.",
                )
            depth = indent // 2
            text = raw.strip()
            weight: object = 1
            if text[0] in "-~+":
                weight = {"-": -1, "~": 0, "+": 1}[text[0]]
                text = text[1:].strip()
            elif text[0] == "*":
                spec, _, rest = text[1:].partition(" ")
                weight = parse_weight(spec, f"'{rest.strip()}' in hierarchy '{hierarchy}' of '{self.name}'")
                text = rest.strip()
            element = self._get_or_add(text)
            if depth == 0:
                if stack:
                    raise ModelError(
                        f"Hierarchy '{hierarchy}' of '{self.name}' has more than one root ('{stack[0][1].name}' and '{element.name}').",
                        suggestion="Give each hierarchy a single top element, or define the other rollup as its own hierarchy.",
                    )
                stack = [(0, element)]
                self.hierarchies[hierarchy] = element.id
                continue
            while stack and stack[-1][0] >= depth:
                stack.pop()
            if not stack or stack[-1][0] != depth - 1:
                raise ModelError(
                    f"Element '{element.name}' in hierarchy '{hierarchy}' of '{self.name}' is indented too deeply.",
                    suggestion="Each level must be indented exactly two spaces more than its parent.",
                )
            listed.setdefault(stack[-1][1].id, []).append((element.id, weight))
            stack.append((depth, element))
        for parent, children in listed.items():
            self._set_children(self.elements[parent], children, hierarchy)

    def add_consolidations(self, spec: Mapping[str, object]) -> None:
        """Consolidations given directly: {parent: [child, [child, weight], ...]} or {parent: {child: weight}}."""
        for parent_name, children in spec.items():
            parent = self._get_or_add(parent_name)
            items = list(children.items()) if isinstance(children, Mapping) else \
                [(c, 1) if isinstance(c, str) else tuple(c) for c in children]  # type: ignore[union-attr]
            pairs = []
            for item in items:
                if len(item) != 2:
                    raise ModelError(f"Child {list(item)!r} of '{parent.name}' in '{self.name}' is not a name or [name, weight].")
                child = self._get_or_add(str(item[0]))
                pairs.append((child.id, item[1]))
            self._set_children(parent, pairs, None)

    def _set_children(self, parent: Element, children: List[Tuple[int, object]], hierarchy: Optional[str]) -> None:
        where = f"'{parent.name}' in '{self.name}'"
        exact = [(c, parse_weight(w, f"'{self.elements[c].name}' under {where}")) for c, w in children]
        seen = set()
        for c, _ in exact:
            if c in seen:
                raise ModelError(f"Element '{self.elements[c].name}' is listed twice under {where}.",
                                 suggestion="List a child once under each parent; give it the combined weight instead.")
            seen.add(c)
        if parent.children:
            if parent.children != exact:
                raise ModelError(
                    f"Consolidated element {where} is defined twice with different children.",
                    suggestion="Define an element's children once; where it appears again, list it without children "
                               "or with exactly the same children and weights.")
            return
        parent.children = exact
        parent.hierarchy = hierarchy if parent.hierarchy is None else parent.hierarchy
        for c, w in exact:
            self.elements[c].parents.append((parent.id, w))

    def check_acyclic(self) -> None:
        state: Dict[int, int] = {}  # 1 = on the current path, 2 = done
        for start in range(len(self.elements)):
            if start in state:
                continue
            stack = [(start, iter(self.elements[start].children))]
            state[start] = 1
            while stack:
                eid, it = stack[-1]
                nxt = next(it, None)
                if nxt is None:
                    state[eid] = 2
                    stack.pop()
                    continue
                child = nxt[0]
                if state.get(child) == 1:
                    path = [self.elements[e].name for e, _ in stack] + [self.elements[child].name]
                    raise ModelError(f"Dimension '{self.name}' has a cycle: {' > '.join(path[path.index(self.elements[child].name):])}.",
                                     suggestion="An element cannot sit under itself; remove one of the links.")
                if child not in state:
                    state[child] = 1
                    stack.append((child, iter(self.elements[child].children)))

    def add_metadata(self, name: str, meta: Mapping[str, object]) -> None:
        element = self._get_or_add(name)
        element.description = str(meta.get("description", element.description))
        element.unit = meta.get("unit", element.unit)  # type: ignore[assignment]
        if "type" in meta:
            element.numeric_type = NumericType.parse(str(meta["type"]))
        if meta.get("format") is not None:
            element.format = checked_format(meta["format"], f"Element '{element.name}' in '{self.name}'")
        element.attributes.update(meta.get("attributes", {}))  # type: ignore[arg-type]
        for alias in meta.get("aliases", []):  # type: ignore[union-attr]
            key = normalise(str(alias))
            if key in self._by_name and self._by_name[key] != element.id:
                other = self.elements[self._by_name[key]].name
                raise ModelError(
                    f"Alias '{alias}' for '{element.name}' in '{self.name}' collides with '{other}'.",
                    suggestion="Choose an alias that is unique within the dimension.",
                )
            self._by_name[key] = element.id
            element.aliases.append(str(alias))

    # ----- lookups ------------------------------------------------------
    def resolve(self, name: str) -> Element:
        key = normalise(name)
        if key in self._by_name:
            return self.elements[self._by_name[key]]
        if key in self.attr_aliases:
            return self.elements[self.attr_aliases[key]]
        raise ModelError(
            f"'{name}' is not an element of dimension '{self.name}'.",
            closest(name, [e.name for e in self.live()]) or [e.name for e in self.live()[:10]],
            "Use one of the closest matches above, or search_elements to find the right name.",
        )

    def has(self, name: str) -> bool:
        return normalise(name) in self._by_name or normalise(name) in self.attr_aliases

    def alias_problem(self, values: Mapping[Coord, object]) -> Optional[Tuple[str, str]]:
        """The first clash among alias attribute values, given every cell of this dimension's
        attribute cube (element id, attribute id) -> value: an alias equal to another element's
        name or legacy alias, or one value given to two elements. None if there is none."""
        if not any(k == "alias" for k, _ in self.attribute_defs.values()):
            return None
        attrs = list(self.attribute_defs)
        seen: Dict[str, Tuple[str, int]] = {}
        for (eid, aid), v in sorted(values.items()):
            attr = attrs[aid]
            if self.attribute_defs[attr][0] != "alias" or v is None:
                continue
            key = normalise(str(v))
            owner = self._by_name.get(key)
            if owner is not None and owner != eid:
                return (f"Alias '{v}' of '{self.elements[eid].name}' (attribute '{attr}' of '{self.name}') is the name of element "
                        f"'{self.elements[owner].name}'.", "Aliases must not clash with element names; choose another value.")
            if key in seen and seen[key][1] != eid:
                return (f"Alias '{v}' (attribute '{attr}' of '{self.name}') is given to both '{self.elements[seen[key][1]].name}' "
                        f"and '{self.elements[eid].name}'.",
                        "Each alias value must belong to one element; clear it on the other element first (in the same write if you like).")
            seen.setdefault(key, (attr, eid))
        return None

    def set_aliases(self, values: Mapping[Coord, object]) -> None:
        """Make the given committed attribute values the dimension's alias lookup."""
        attrs = list(self.attribute_defs)
        self.attr_aliases, self.alias_values = {}, {}
        for (eid, aid), v in sorted(values.items()):
            attr = attrs[aid]
            if self.attribute_defs[attr][0] == "alias" and v is not None:
                self.attr_aliases.setdefault(normalise(str(v)), eid)
                self.alias_values.setdefault(eid, {})[attr] = str(v)

    def is_leaf(self, eid: int) -> bool:
        return not self.elements[eid].children

    def live_attributes(self) -> List[str]:
        """The attributes, without deleted ones (8b)."""
        return [a for a in self.attribute_defs if normalise(a) not in self.attr_deleted]

    def live(self) -> List["Element"]:
        """The elements, without deleted ones (8b)."""
        return [e for e in self.elements if not e.deleted] if self._deleted else self.elements

    def id_of(self, name: str) -> Optional[int]:
        """An element's id by its name, deleted ones too (cells move by name, 8b)."""
        key = normalise(name)
        return self._by_name.get(key, self._deleted.get(key))

    def delete_names(self, names: List[str]) -> None:
        """8b: the document's deleted elements: each keeps its id and nothing else."""
        for name in names:
            if normalise(name) in self._by_name:
                raise ModelError(f"Element '{name}' of '{self.name}' is listed as deleted and is in the dimension too.", [name],
                                 "Take it out of 'deleted_elements' to keep it, or out of the dimension to delete it.")
            e = self._get_or_add(str(name))
            e.deleted = True
            del self._by_name[normalise(e.name)]
            self._deleted[normalise(e.name)] = e.id

    @property
    def leaf_ids(self) -> List[int]:
        return [e.id for e in self.elements if not e.children and not e.deleted]

    def leaves_under(self, eid: int) -> Dict[int, int]:
        """Leaf descendants with their effective weight (product along the path), zeros dropped."""
        if eid not in self._cache_leaves:
            element = self.elements[eid]
            if not element.children:
                result = {eid: 1}
            else:
                result: Dict[int, object] = {}
                for child, weight in element.children:
                    if weight == 0:
                        continue
                    for leaf, w in self.leaves_under(child).items():
                        result[leaf] = result.get(leaf, 0) + weight * w
                result = {k: _whole(v) for k, v in result.items() if v != 0}
            self._cache_leaves[eid] = result
        return self._cache_leaves[eid]

    def ancestor_weights(self, leaf: int) -> Dict[int, int]:
        """The leaf itself (weight 1) and every consolidated element above it with a non-zero effective weight."""
        if self._ancestors is None:
            inverse: Dict[int, Dict[int, int]] = {l: {l: 1} for l in self.leaf_ids}
            for element in self.elements:
                if element.children:
                    for l, w in self.leaves_under(element.id).items():
                        inverse[l][element.id] = w
            self._ancestors = inverse
        return self._ancestors[leaf]

    def leaf_set_under(self, eid: int) -> FrozenSet[int]:
        """All leaf descendants, including zero-weight ones."""
        if eid not in self._cache_leafset:
            element = self.elements[eid]
            if not element.children:
                result = frozenset([eid])
            else:
                result = frozenset().union(*(self.leaf_set_under(c) for c, _ in element.children))
            self._cache_leafset[eid] = result
        return self._cache_leafset[eid]

    def descendants(self, eid: int) -> FrozenSet[int]:
        """The element itself and every element below it."""
        if eid not in self._cache_desc:
            element = self.elements[eid]
            result = frozenset([eid]).union(*(self.descendants(c) for c, _ in element.children))
            self._cache_desc[eid] = result
        return self._cache_desc[eid]

    def leaf_set_under_all(self) -> FrozenSet[int]:
        """Every leaf of the dimension (cached)."""
        if not hasattr(self, "_all_leaves") or self._all_leaves is None:
            self._all_leaves = frozenset(self.leaf_ids)
        return self._all_leaves

    @property
    def roots(self) -> List[int]:
        """Consolidated elements with no parent, in definition order."""
        return [e.id for e in self.elements if e.children and not e.parents]

    def view_hierarchies(self) -> Dict[str, int]:
        """Named hierarchies, then each other root under its own name: the hierarchies stored
        views can aggregate by (when tree-shaped). The engine builds the same list."""
        out = dict(self.hierarchies)
        for r in self.roots:
            if r not in out.values() and self.elements[r].name not in out:
                out[self.elements[r].name] = r
        return out

    def depth(self) -> int:
        memo: Dict[int, int] = {}

        def walk(eid: int) -> int:
            if eid not in memo:
                children = self.elements[eid].children
                memo[eid] = 1 + (max(walk(c) for c, _ in children) if children else 0)
            return memo[eid]

        return max((walk(root) for root in self.roots), default=1)

    def display_name(self, eid: int) -> str:
        """The element as explanations show it: its display_alias value if it has one, else its name."""
        if self.display_alias:
            value = self.alias_values.get(eid, {}).get(self.display_alias)
            if value:
                return value
        return self.elements[eid].name

    def closed_mark(self) -> Optional[int]:
        """The last leaf, by element id, that closed_through covers (a total covers its leaves)."""
        if self.closed_through is None:
            return None
        return max(self.leaf_set_under(self.closed_through), default=self.closed_through)

    def summary(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "elements": len(self.live()),
            "leaves": len(self.leaf_ids),
            "hierarchies": {h: self.elements[r].name for h, r in self.hierarchies.items()},
            **({"roots": len(self.roots)} if len(self.roots) > len(self.hierarchies) else {}),
            "depth": self.depth(),
        }


def default_name(dim: Dimension) -> Optional[str]:
    """The element a cell stands for when it leaves the dimension out: the declared default,
    else the root of the first hierarchy, else the only root, else the only element."""
    if dim.default is not None:
        return dim.elements[dim.default].name
    if dim.hierarchies:
        return dim.elements[next(iter(dim.hierarchies.values()))].name
    roots = dim.roots
    if len(roots) == 1:
        return dim.elements[roots[0]].name
    live = dim.live()
    return live[0].name if len(live) == 1 else None


CUBE_KINDS = ("model", "attribute", "system", "input")
ATTRIBUTE_KINDS = ("alias", "text", "numeric", "date")


def checked_format(value: object, whose: str) -> str:
    """A display format from a model document, checked: the format language of docs/display-formats.md."""
    if not isinstance(value, str):
        raise ModelError(f"{whose} has format {value!r}, but a format is text.", FORMAT_OPTIONS, FORMAT_SUGGESTION)
    problem = format_problem(value)
    if problem:
        raise ModelError(f"{whose}: {problem}", FORMAT_OPTIONS, FORMAT_SUGGESTION)
    return value


class Cube:
    def __init__(self, name: str, dims: List[Dimension], description: str = "",
                 type_dimensions: Optional[List[str]] = None, rules_text: Optional[List[str]] = None,
                 default_type: Optional[str] = None, kind: str = "model", of: Optional[str] = None,
                 rule_descriptions: Optional[List[Optional[str]]] = None, order: Optional[Sequence[str]] = None,
                 added_at: Optional[Mapping[str, str]] = None, removed_at: Optional[Mapping[str, str]] = None,
                 default_format: Optional[str] = None) -> None:
        self.name = name
        # model: a planning cube. attribute: the attributes of dimension `of`, generated from its
        # declaration (every element, total or leaf, is a cell there; nothing consolidates).
        # input: the inputs held under cube `of`'s rule cells that stet (4b.2c), at the same cells.
        self.kind = kind
        self.of = of
        self.dims = dims
        self.description = description
        self.dim_pos: Dict[str, int] = {normalise(d.name): i for i, d in enumerate(dims)}
        self.type_dimensions = [self.dim_index(n) for n in (type_dimensions or [])]
        # The type of cells no type-dimension element types. Fixed only: float cells do not
        # consolidate, so a float default would leave every total empty.
        self.default_type = DEFAULT_TYPE if default_type is None else NumericType.parse(str(default_type))
        if self.default_type.kind != "fixed":
            raise ModelError(f"Cube '{name}' has default type {self.default_type}, but a cube's default type must be fixed.",
                             ["fixed(0)", "fixed(2)", "fixed(6)"],
                             "Give the cube a fixed default such as fixed(6), and type ratio elements float individually.")
        # The format of cells no type-dimension element formats (docs/display-formats.md).
        self.default_format = None if default_format is None else checked_format(default_format, f"Cube '{name}'")
        self.rules_text = list(rules_text or [])
        self.rule_descriptions = list(rule_descriptions or [None] * len(self.rules_text))
        self.rules: list = []  # compiled by Model.compile_rules
        self.deleted = False  # 8b: deleted: keeps its id and cells (for a revert); no name reaches it
        # The order people and agents see the dimensions in (restructure_cube order, Dec 5), as
        # positions in dims; None: as stored. Metadata only: cells are addressed by name.
        self.order: Optional[List[int]] = self._order(order)
        # Where the cube put its cells when a dimension was added to it (restructure_cube add,
        # Dec 6): dimension position -> element id. Cells move between a model with the
        # dimension and one without it by this element (_Move), in both directions.
        self.added_at: Dict[int, int] = self._added_at(added_at)
        # Where the cube kept its cells when a dimension was removed from it (restructure_cube
        # remove, Dec 7): dimension name (normalised) -> the kept element's name. Cells move
        # between a model with the dimension and one without it by this element (_Move), as by
        # added_at. Checked against the dimension where it is used: the dimension may be
        # renamed, deleted or gone from the model since.
        if removed_at is not None and (not isinstance(removed_at, Mapping)
                                       or not all(isinstance(k, str) and isinstance(v, str) for k, v in removed_at.items())):
            raise ModelError(f"Cube '{name}' has a removed_at that is not a map of dimensions to elements.", [],
                             'Write removed_at like {"Currency": "AUD"}.')
        self.removed_at: Dict[str, str] = {normalise(k): v for k, v in (removed_at or {}).items()}

    def _added_at(self, added_at: Optional[Mapping[str, str]]) -> Dict[int, int]:
        if added_at is None:
            return {}
        own = [d.name for d in self.dims]
        if not isinstance(added_at, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in added_at.items()):
            raise ModelError(f"Cube '{self.name}' has an added_at that is not a map of its dimensions to elements.", own,
                             'Write added_at like {"Currency": "AUD"}.')
        out: Dict[int, int] = {}
        for dname, el in added_at.items():
            if normalise(dname) not in self.dim_pos:
                raise ModelError(f"Cube '{self.name}' has no dimension '{dname}' (added_at).", own, "Use one of the cube's dimensions.")
            p = self.dim_pos[normalise(dname)]
            eid = self.dims[p].id_of(el)
            if eid is None or self.dims[p].elements[eid].children:
                raise ModelError(f"'{el}' is not a leaf of '{self.dims[p].name}' (added_at of cube '{self.name}').",
                                 [], "Name the leaf the cube's cells went to.")
            out[p] = eid
        return out

    def _order(self, order: Optional[Sequence[str]]) -> Optional[List[int]]:
        if order is None:
            return None
        own = [d.name for d in self.dims]
        if isinstance(order, str) or not isinstance(order, (list, tuple)) or not all(isinstance(x, str) for x in order):
            raise ModelError(f"Cube '{self.name}' has an order that is not a list of its dimensions.", own,
                             "Write order as every dimension of the cube once, in the order to show them.")
        pos = []
        for x in order:
            if normalise(x) not in self.dim_pos:
                raise ModelError(f"Cube '{self.name}' has no dimension '{x}'.", own, "Use one of the cube's dimensions.")
            if self.dim_pos[normalise(x)] in pos:
                raise ModelError(f"'{self.dims[self.dim_pos[normalise(x)]].name}' is in the order of cube '{self.name}' twice.", own,
                                 "Name each dimension once.")
            pos.append(self.dim_pos[normalise(x)])
        if len(pos) != len(own):
            missing = [n for i, n in enumerate(own) if i not in pos]
            raise ModelError(f"The order of cube '{self.name}' leaves out {', '.join(repr(m) for m in missing)}.", own,
                             "Name every dimension of the cube once.")
        return None if pos == list(range(len(own))) else pos

    def shown_dims(self) -> List["Dimension"]:
        """The cube's dimensions in the order people and agents see them."""
        return self.dims if not getattr(self, "order", None) else [self.dims[p] for p in self.order]

    def __setstate__(self, state: dict) -> None:
        state.setdefault("kind", "model")  # saved states from before cube kinds
        state.setdefault("of", None)
        state.setdefault("deleted", False)
        state.setdefault("order", None)
        state.setdefault("added_at", {})
        state.setdefault("removed_at", {})
        self.__dict__.update(state)

    def dim_index(self, name: str) -> int:
        key = normalise(name)
        if key not in self.dim_pos:
            raise ModelError(
                f"Cube '{self.name}' has no dimension '{name}'.",
                [d.name for d in self.dims],
                "Use one of the cube's dimensions.",
            )
        return self.dim_pos[key]

    def attribute_kind(self, aid: int) -> Optional[str]:
        """An attribute cube's attribute kind (alias, text, numeric, date) by its element id."""
        name = self.dims[1].elements[aid].name
        found = self.dims[0].attribute_defs.get(name)
        return None if found is None else found[0]

    def cell_format(self, coord: Coord) -> Optional[str]:
        """The format a cell takes (docs/display-formats.md): the first type dimension's element at
        the cell that declares one, else the cube's default_format; None: the type's default."""
        for pos in self.type_dimensions:
            fmt = self.dims[pos].elements[coord[pos]].format
            if fmt is not None:
                return fmt
        return self.default_format

    def cell_type(self, coord: Coord) -> NumericType:
        for pos in self.type_dimensions:
            element = self.dims[pos].elements[coord[pos]]
            if element.numeric_type is not None:
                return element.numeric_type
        return self.default_type

    def is_leaf_coord(self, coord: Coord) -> bool:
        if self.kind == "attribute":
            return True  # an element's attribute is its own value, never a sum
        return all(dim.is_leaf(e) for dim, e in zip(self.dims, coord))

    def coord(self, names: Mapping[str, str]) -> Coord:
        """Build a coordinate from {dimension: element name}. Every dimension is required."""
        given = {self.dim_index(d): n for d, n in names.items()}
        missing = [d.name for i, d in enumerate(self.dims) if i not in given]
        if missing:
            raise ModelError(
                f"The coordinate for cube '{self.name}' is missing dimensions: {', '.join(missing)}.",
                [d.name for d in self.dims],
                "Give one element for every dimension of the cube.",
            )
        return tuple(self.dims[i].resolve(given[i]).id for i in range(len(self.dims)))

    def names(self, coord: Coord) -> Dict[str, str]:
        return {d.name: d.elements[e].name for d, e in zip(self.dims, coord)}

    def check_input(self, coord: Coord, value: object, where: Optional[str] = None) -> Optional[Decimal]:
        """Validate a value written to a cell. Returns the value at the cell's scale, or None for empty.

        Inputs go to leaf cells that no rule calculates, with no more decimals than the cell type allows.
        """
        where = where or f"Cell {self.names(coord)} of cube '{self.name}'"
        if not self.is_leaf_coord(coord):
            consolidated = [d.name + ":" + d.elements[e].name for d, e in zip(self.dims, coord) if not d.is_leaf(e)]
            raise DataError(f"{where} targets consolidated elements: {', '.join(consolidated)}.",
                            suggestion="Write to leaf elements only; totals are calculated. Spreading is not supported yet.")
        for rule in self.rules:
            if rule.matches(coord, True):
                if rule.stet_ref is not None:
                    break  # held under the rule (4b.2c): an engine routes it to the companion cube
                raise DataError(f"{where} is calculated by rule '{rule.name}', so it cannot hold input.",
                                suggestion="Write the rule's inputs instead, or narrow the rule's target.")
        if self.kind == "link" and not getattr(self, "filling", False):
            raise DataError(f"{where} is in link '{self.name}', which holds {self.of}'s values and cannot be written.",
                            suggestion=f"Change the values in {self.of}; the link follows its commits.")
        numeric_type = self.cell_type(coord)
        if numeric_type.kind == "text":
            text = _check_text(value, where)
            if text is not None and self.kind == "attribute" and self.attribute_kind(coord[1]) == "date":
                from . import dates
                day = dates.iso(text)
                if day is None:
                    raise DataError(f"{where} is a date, but {text!r} is not a date.", suggestion=dates.SUGGESTION)
                return day  # type: ignore[return-value]  # kept in ISO form
            return text
        if value is None or str(value).strip() == "":
            return None
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise DataError(f"{where} is a {numeric_type} cell, but the value {value} is not a number.",
                            suggestion='Write numbers as decimal strings, such as "1250.00"; text belongs in text cells.') from None
        if numeric_type.kind == "fixed":
            quantum = Decimal(1).scaleb(-numeric_type.scale)
            # Stored as a 64-bit integer at the store scale (at least 2 places): 18 digits there.
            store_scale = max(numeric_type.scale, MIN_STORE_SCALE)
            largest = Decimal(10 ** STORE_DIGITS - 1).scaleb(-store_scale).quantize(quantum, rounding=ROUND_FLOOR)
            if number.is_finite() and abs(number) > largest:
                raise DataError(f"{where} has value {number}, which is too large for its type {numeric_type}: the largest is {largest}.",
                                suggestion="Store the measure in a larger unit (thousands or millions), or give it fewer decimal places.")
            if number != number.quantize(quantum):
                raise DataError(f"{where} has value {number}, which has more decimals than its type {numeric_type} allows.",
                                suggestion=f"Round the value to {numeric_type.scale} decimal places first.")
            number = number.quantize(quantum)
        return None if number == 0 else number


ATTRIBUTE_SUGGESTION = ('Declare it under the dimension\'s "attributes", such as "attributes": {"Currency": {"kind": "text"}} '
                        '(kind alias, text or numeric), or fix its name.')


def _declare_attributes(dim: "Dimension", spec: object) -> None:
    """A dimension's attribute declarations: {name: {"kind": alias|text|numeric, "type": ...}}."""
    if not spec:
        return
    if not isinstance(spec, Mapping):
        raise ModelError(f"Dimension '{dim.name}' has 'attributes' that is not an object of attribute name to declaration.",
                         suggestion='Write "attributes": {"Region": {"kind": "text"}, "Code": {"kind": "alias"}}.')
    for name, decl in spec.items():
        kind = decl.get("kind") if isinstance(decl, Mapping) else None
        decl = decl if isinstance(decl, Mapping) else {}
        if kind not in ATTRIBUTE_KINDS:
            raise ModelError(f"Attribute '{name}' of '{dim.name}' has kind {kind!r}.", list(ATTRIBUTE_KINDS),
                             "Use alias for alternative names, text for labels and codes, numeric for numbers, date for dates.")
        if kind == "numeric":
            cell_type = NumericType.parse(str(decl.get("type", "fixed(2)")))
            if cell_type.kind != "fixed":
                raise ModelError(f"Numeric attribute '{name}' of '{dim.name}' has type {cell_type}.", ["fixed(0)", "fixed(2)", "fixed(6)"],
                                 "Give a numeric attribute a fixed type, such as fixed(0) for flags and codes, or make it a text attribute.")
        else:
            if "type" in decl:
                raise ModelError(f"Attribute '{name}' of '{dim.name}' is {kind}, which takes no type.", None,
                                 "Remove 'type'; only numeric attributes have one.")
            cell_type = NumericType("text", 0)
        if normalise(name) in {normalise(n) for n in dim.attribute_defs}:
            raise ModelError(f"Dimension '{dim.name}' declares attribute '{name}' twice.")
        description = decl.get("description")
        if description is not None and not isinstance(description, str):
            raise ModelError(f"Attribute '{name}' of '{dim.name}' has description {description!r}.", None,
                             'Write the description as text, such as "Sales region after the FY24 restructure".')
        dim.attribute_defs[str(name)] = (kind, cell_type)
        if description:
            dim.attr_descriptions[str(name)] = description
        if decl.get("deleted") is True:  # 8b: kept declared, so every attribute keeps its id
            dim.attr_deleted.add(normalise(str(name)))


def _attribute_cubes(dims: Dict[str, "Dimension"], cubes: Dict[str, "Cube"]) -> Dict[str, Dict[Coord, object]]:
    """For each dimension with declared attributes: the '#_<Dimension>_' dimension, the
    '#_<Dimension>' cube (kind attribute) and its values from the elements' entries. Model names
    cannot start with '#_', so these never clash with them."""
    data: Dict[str, Dict[Coord, object]] = {}
    for dim in list(dims.values()):
        if not dim.attribute_defs:
            continue
        adim = Dimension(attribute_dimension_name(dim.name), f"The attributes of {dim.name}.")
        for name, (kind, cell_type) in dim.attribute_defs.items():
            adim.add_metadata(name, {"type": str(cell_type), "description": f"{kind} attribute"})
        cube_name = attribute_cube_name(dim.name)
        dims[adim.name] = adim
        for name in dim.attribute_defs:  # 8b: a deleted attribute is a deleted element here: its values go
            if normalise(name) in dim.attr_deleted:
                e = adim.resolve(name)
                e.deleted = True
                del adim._by_name[normalise(e.name)]
                adim._deleted[normalise(e.name)] = e.id
        cube = Cube(cube_name, [dim, adim], f"The attributes of {dim.name}.", [adim.name], kind="attribute", of=dim.name)
        adim.deleted = cube.deleted = dim.deleted  # 8b: they go with their dimension
        cubes[cube_name] = cube
        values: Dict[Coord, object] = {}
        for e in dim.elements:
            for attr, value in e.attributes.items():
                if normalise(attr) in dim.attr_deleted:
                    continue  # a deleted attribute's values are not loaded
                matches = [n for n in dim.attribute_defs if normalise(n) == normalise(attr)]
                if not matches:
                    raise ModelError(f"Element '{e.name}' of '{dim.name}' has a value for attribute '{attr}', which '{dim.name}' does not declare.",
                                     list(dim.attribute_defs), ATTRIBUTE_SUGGESTION)
                aid = adim.resolve(matches[0]).id
                try:
                    v = cube.check_input((e.id, aid), value, f"Attribute '{matches[0]}' of '{e.name}' in '{dim.name}'")
                except DataError as exc:
                    raise ModelError(exc.problem, exc.valid_options, exc.suggestion) from None
                if v is None:
                    continue
                values[(e.id, aid)] = v
        problem = dim.alias_problem(values)
        if problem:
            raise ModelError(problem[0], suggestion=problem[1])
        dim.set_aliases(values)
        data[cube_name] = values
    return data


def _check_text(value: object, where: str) -> Optional[str]:
    """A value for a text cell: a string, kept exactly as given. The empty string clears it."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise DataError(f"{where} is a text cell, but the value {value!r} is not text.",
                        suggestion=f'Write text as a JSON string, for example "{value}", or "" to clear the cell.')
    size = len(value.encode("utf-8"))
    if size > MAX_TEXT_BYTES:
        raise DataError(f"{where} gets {size} bytes of text, over the limit of {MAX_TEXT_BYTES}.",
                        suggestion="Shorten the text; keep long documents outside the model and store a reference to them.")
    return value


SETTINGS = {"max_new_spread_cells": 1000, "decimal": ".", "max_rule_fan_cells": 100_000}  # model settings and their defaults
DECIMALS = (".", ",")  # the decimal separators load_data reads

# The model document's formats. 0: the syntax before "format" existed (no "format" key); lenient.
# 1: rules in words ('for leaves', '/'), rules may be objects with a description, unknown keys
# refused, and element attributes must be declared.
FORMATS = (0, 1)
CURRENT_FORMAT = 1
DOC_KEYS = ("format", "name", "description", "settings", "dimensions", "cubes", "links", "rights")
DIMENSION_KEYS = ("name", "description", "hierarchies", "consolidations", "elements", "attributes", "default", "display_alias", "closed_through", "subsets",
                  "deleted_elements", "deleted", "grants")
ELEMENT_KEYS = ("description", "unit", "type", "format", "aliases", "attributes")
CUBE_KEYS = ("name", "description", "kind", "dimensions", "type_dimensions", "rules", "default_type", "default_format", "deleted", "order", "added_at", "removed_at")
RULE_KEYS = ("rule", "description")
FORMAT_0_WARNING = ('model.json has no "format", so it is read as format 0, the syntax before format 1. '
                    'Run niisa upgrade MODEL_DIR to rewrite it as format 1 (docs/model-format.md).')


def document_format(doc: Mapping[str, object]) -> int:
    """The model document's format: its "format", or 0 when it has none."""
    if "format" not in doc:
        return 0
    value = doc["format"]
    if isinstance(value, bool) or not isinstance(value, int) or value not in FORMATS:
        raise ModelError(f"The model document has format {value!r}, which this version of niisa cannot read.",
                         [str(f) for f in FORMATS], f'Write "format": {CURRENT_FORMAT}, the current format.')
    return value


def check_keys(spec: object, allowed: Tuple[str, ...], what: str) -> None:
    """Format 1: an object with only the allowed keys."""
    if not isinstance(spec, Mapping):
        raise ModelError(f"{what} is {spec!r}, not an object.", list(allowed), "Write it as a JSON object with the keys listed.")
    for key in spec:
        if key not in allowed:
            raise ModelError(f"{what} has an unknown key '{key}'.", closest(str(key), allowed) or list(allowed),
                             "Fix the key's name, or leave it out.")


def rule_specs(spec: object, cube: str, fmt: int) -> Tuple[List[str], List[Optional[str]]]:
    """A cube's "rules": the rule texts and their descriptions. Format 1 takes a string or
    {"rule": text, "description": text} for each rule; format 0 takes strings."""
    texts: List[str] = []
    descriptions: List[Optional[str]] = []
    for i, item in enumerate(spec or []):  # type: ignore[union-attr]
        what = f"Rule {i + 1} of cube '{cube}'"
        if fmt and isinstance(item, Mapping):
            check_keys(item, RULE_KEYS, what)
            text, description = item.get("rule"), item.get("description")
            if not isinstance(text, str):
                raise ModelError(f"{what} has no rule text.", None,
                                 'Write {"rule": "rule <name> for leaves: [Target] = <expression>", "description": "..."}.')
            if description is not None and not isinstance(description, str):
                raise ModelError(f"{what} has a description that is not text.", None, "Write the description as a JSON string.")
            texts.append(text)
            descriptions.append(description or None)
        elif fmt and not isinstance(item, str):
            raise ModelError(f"{what} is {item!r}, not a rule.", None,
                             'Write the rule as text, or as {"rule": "...", "description": "..."}.')
        else:
            texts.append(item)  # type: ignore[arg-type]
            descriptions.append(None)
    return texts, descriptions
MAX_SETTING = 1_000_000_000


def model_settings(given: object) -> Dict[str, object]:
    """The model document's "settings", checked, with defaults for those it leaves out."""
    out = dict(SETTINGS)
    if given is None:
        return out
    if not isinstance(given, Mapping):
        raise ModelError("The model's 'settings' must be an object.", None, 'Write "settings": {"max_new_spread_cells": 1000}.')
    for key, value in given.items():
        if key not in SETTINGS:
            raise ModelError(f"Unknown setting '{key}'.", list(SETTINGS), "Leave it out, or use one of the settings listed.")
        if key == "decimal":
            if value not in DECIMALS or not isinstance(value, str):
                raise ModelError(f"Setting 'decimal' must be \".\" or \",\", not {value!r}.", list(DECIMALS),
                                 'Write "decimal": "," when files write 1.234,56, or leave it out for 1234.56.')
        elif not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_SETTING:
            raise ModelError(f"Setting '{key}' must be a whole number from 0 to {MAX_SETTING}, not {value!r}.", None,
                             f'Write "{key}": {SETTINGS[key]} (the default).')
        out[key] = value
    return out


class Model:
    settings: Dict[str, object] = SETTINGS  # for models saved before settings existed
    format = 0  # for models saved before formats existed
    warnings: List[str] = []

    def __init__(self, name: str, dimensions: Dict[str, Dimension], cubes: Dict[str, Cube],
                 description: str = "") -> None:
        self.name = name
        self.settings: Dict[str, object] = dict(SETTINGS)
        self.description = description
        self.dimensions = dimensions
        self.cubes = cubes
        self.grants: Dict[str, List[dict]] = {}  # security step 1a: each dimension's checked grants (grants.py)
        self.rights_rules: list = []  # security step 4a: the compiled rights rules (rights_rules.py)
        # Attribute values from the model document, per attribute cube: the starting inputs of
        # those cubes, unless the data given to an engine already holds the cube.
        self.attribute_data: Dict[str, Dict[Coord, object]] = {}

    def initial_data(self, data: Mapping[str, Mapping[Coord, object]]) -> Dict[str, Dict[Coord, object]]:
        """The given cube data, plus the model's attribute values for attribute cubes it does not hold."""
        out = {name: dict(cells) for name, cells in data.items()}
        for name, cells in getattr(self, "attribute_data", {}).items():
            out.setdefault(name, dict(cells))
        return self.routed(out)

    def held_rule(self, cube: "Cube", coord: Coord):
        """The rule with stet that calculates leaf cell coord, whose input the companion cube
        holds (4b.2c); None when the cell is an ordinary input (or a total)."""
        if not cube.is_leaf_coord(coord):
            return None
        for rule in cube.rules:
            if rule.matches(coord, True):
                return rule if rule.stet_ref is not None else None
        return None

    def route(self, cube_name: str, coord: Coord) -> str:
        """Where an input written to a cell is stored: the cube, or its companion when a rule
        with stet calculates the cell."""
        cube = self.cubes[cube_name]
        return input_cube_name(cube.name) if self.held_rule(cube, coord) is not None else cube.name

    def routed(self, data: Mapping[str, Mapping[Coord, object]]) -> Dict[str, Dict[Coord, object]]:
        """Inputs by cube, with those under rules that stet moved to the companion cubes."""
        out: Dict[str, Dict[Coord, object]] = {}
        for name, cells in data.items():
            cube = self.cubes.get(name)
            for coord, value in cells.items():
                where = name if cube is None or not cube.rules or cube.kind != "model" else self.route(name, coord)
                out.setdefault(where, {})[coord] = value
            out.setdefault(name, {})
        return out

    def unrouted(self, data: Mapping[str, Mapping[Coord, object]]) -> Dict[str, Dict[Coord, object]]:
        """The inverse of routed: the companions' inputs back under their cubes."""
        out: Dict[str, Dict[Coord, object]] = {}
        for name, cells in data.items():
            cube = self.cubes.get(name)
            where = cube.of if cube is not None and cube.kind == "input" else name
            out.setdefault(where, {}).update(cells)
        return out

    # ----- loading ------------------------------------------------------
    @staticmethod
    def from_dict(doc: Mapping[str, object], ledger: Optional[Mapping[str, object]] = None) -> "Model":
        """The model a document describes. With a ledger (ledger.py: the names, in id order, of
        the model compiled before), those names keep their ids and new ones follow."""
        fmt = document_format(doc)
        if fmt:
            check_keys(doc, DOC_KEYS, "The model document")
        dims: Dict[str, Dimension] = {}
        for spec in doc.get("dimensions", []):  # type: ignore[union-attr]
            if fmt:
                check_keys(spec, DIMENSION_KEYS, f"Dimension {spec.get('name', '?')!r}" if isinstance(spec, Mapping) else "A dimension")
            dim = Dimension(spec["name"], spec.get("description", ""))
            if is_system_name(dim.name):
                raise ModelError(f"Dimension '{dim.name}' starts with '{SYSTEM_PREFIX}', which is reserved for the names niisa generates.",
                                 None, RESERVED_SUGGESTION)
            if normalise(dim.name) in {normalise(n) for n in dims}:
                raise ModelError(f"Dimension '{dim.name}' is defined twice.")
            for hierarchy, outline in spec.get("hierarchies", {}).items():
                dim.add_hierarchy(hierarchy, outline)
            dim.add_consolidations(spec.get("consolidations", {}))
            elements = spec.get("elements", {})
            if isinstance(elements, list):
                elements = {name: {} for name in elements}
            for name, meta in elements.items():
                if fmt and meta is not None:
                    check_keys(meta, ELEMENT_KEYS, f"Element '{name}' of '{dim.name}'")
                dim.add_metadata(name, meta or {})
            if not dim.elements:
                raise ModelError(f"Dimension '{dim.name}' has no elements.")
            dim.delete_names(list(spec.get("deleted_elements") or []))
            dim.deleted = spec.get("deleted") is True
            dim.check_acyclic()
            _declare_attributes(dim, spec.get("attributes"))
            if fmt and not dim.attribute_defs:
                given = next((e for e in dim.elements if e.attributes), None)
                if given is not None:
                    attr = next(iter(given.attributes))
                    raise ModelError(f"Element '{given.name}' of '{dim.name}' has a value for attribute '{attr}', which '{dim.name}' does not declare.",
                                     [], ATTRIBUTE_SUGGESTION)
            if spec.get("default") is not None:
                dim.default = dim.resolve(str(spec["default"])).id
            if spec.get("closed_through") is not None:
                dim.closed_through = dim.resolve(str(spec["closed_through"])).id
            if spec.get("display_alias") is not None:
                given = str(spec["display_alias"])
                aliases = [n for n, (k, _) in dim.attribute_defs.items() if k == "alias"]
                match = next((n for n in aliases if normalise(n) == normalise(given)), None)
                if match is None:
                    raise ModelError(f"Dimension '{dim.name}' names '{given}' as its display_alias, but '{dim.name}' has no alias attribute of that name.", aliases,
                                     "Declare it in the dimension's attributes with \"kind\": \"alias\", or name one of the alias attributes listed.")
                dim.display_alias = match
            dims[dim.name] = dim
        by_norm = {normalise(n): d for n, d in dims.items()}
        cubes: Dict[str, Cube] = {}
        for spec in doc.get("cubes", []):  # type: ignore[union-attr]
            if fmt:
                check_keys(spec, CUBE_KEYS, f"Cube {spec.get('name', '?')!r}" if isinstance(spec, Mapping) else "A cube")
            if is_system_name(str(spec["name"])):
                raise ModelError(f"Cube '{spec['name']}' starts with '{SYSTEM_PREFIX}', which is reserved for the names niisa generates.",
                                 None, RESERVED_SUGGESTION)
            if normalise(str(spec["name"])) in {normalise(n) for n in cubes}:
                raise ModelError(f"Cube '{spec['name']}' is defined twice.")
            kind = spec.get("kind", "model")
            if kind != "model":
                raise ModelError(f"Cube '{spec['name']}' declares kind '{kind}', but only model cubes can be declared.",
                                 ["model"],
                                 "Attribute cubes are generated from a dimension's 'attributes'; system cubes belong to the engine. "
                                 "Leave kind out, or set it to 'model'.")
            cube_dims = []
            for dname in spec["dimensions"]:
                if normalise(dname) not in by_norm:
                    raise ModelError(
                        f"Cube '{spec['name']}' uses unknown dimension '{dname}'.",
                        closest(dname, dims) or list(dims),
                        "Define the dimension first or fix the name.",
                    )
                if by_norm[normalise(dname)].deleted and not spec.get("deleted"):
                    live = [n for n, x in dims.items() if not x.deleted]
                    raise ModelError(f"Cube '{spec['name']}' uses unknown dimension '{dname}'.", closest(dname, live) or live,
                                     "Define the dimension first or fix the name.")
                cube_dims.append(by_norm[normalise(dname)])
            texts, descriptions = rule_specs(spec.get("rules"), str(spec["name"]), fmt)
            cubes[spec["name"]] = Cube(spec["name"], cube_dims, spec.get("description", ""),
                                       spec.get("type_dimensions"), texts, spec.get("default_type"),
                                       rule_descriptions=descriptions, order=spec.get("order"), added_at=spec.get("added_at"),
                                       removed_at=spec.get("removed_at"), default_format=spec.get("default_format"))
            cubes[spec["name"]].deleted = bool(spec.get("deleted"))
        from .links import parse_links  # local import avoids a cycle
        links = {}
        gone = {normalise(str(s.get("name"))) for s in doc.get("links") or [] if isinstance(s, Mapping) and s.get("deleted") is True}
        for link, link_dims, link_type in parse_links(doc.get("links"), dims):
            if normalise(link.name) in {normalise(n) for n in cubes} or is_system_name(link.name):
                raise ModelError(f"Link '{link.name}' has the name of a cube, or a reserved one.", list(cubes), "Give the link its own name.")
            cubes[link.name] = Cube(link.name, link_dims, f"Linked from {link.model}::{link.cube} (read only).", None, [], link_type,
                                    kind="link", of=f"{link.model}::{link.cube}")
            if normalise(link.name) in gone:  # 8b: a deleted link keeps its cube's id, hidden, and is filled no more
                cubes[link.name].deleted = True
                continue
            links[link.name] = link
        attribute_data = _attribute_cubes(dims, cubes)
        if ledger is not None:
            from .ledger import apply_ledger  # local import avoids a cycle

            dims, cubes, attribute_data = apply_ledger(dims, cubes, attribute_data, ledger)
        model = Model(str(doc.get("name", "model")), dims, cubes, str(doc.get("description", "")))
        model.settings = model_settings(doc.get("settings"))
        model.format = fmt
        model.warnings = [] if fmt else [FORMAT_0_WARNING]
        model.attribute_data = attribute_data
        model.links = links  # 4b.5: link cubes, filled by the server (links.py)
        model.validate()
        from .subsets import define_subsets  # local import avoids a cycle

        specs = {normalise(spec["name"]): spec.get("subsets") for spec in doc.get("dimensions", [])}  # type: ignore[union-attr]
        for dim in dims.values():  # attribute dimensions too: every dimension has standard subsets
            define_subsets(model, dim, specs.get(normalise(dim.name)))
        from .grants import check_grants  # security step 1a: after the subsets, which grants can name

        grant_specs = {normalise(spec["name"]): spec.get("grants") for spec in doc.get("dimensions", [])}  # type: ignore[union-attr]
        model.grants = {dim.name: check_grants(model, dim, grant_specs.get(normalise(dim.name))) for dim in dims.values()}
        model.grants = {k: v for k, v in model.grants.items() if v}
        model.compile_rules()  # after the subsets: a format 1 rule's target can name one
        from .rights_rules import check_rights_rules  # security step 4a: compiled as rules of their cubes

        model.rights_rules = check_rights_rules(model, doc.get("rights"))
        model.source = copy.deepcopy(dict(doc))  # the document, which structure changes (8a) edit
        return model

    @staticmethod
    def load(path: "str | Path") -> "Model":
        path = Path(path)
        if path.is_dir():
            path = path / "model.json"
        with open(path) as handle:
            return Model.from_dict(json.load(handle))

    # ----- checks -------------------------------------------------------
    def validate(self) -> None:
        for dim in self.dimensions.values():
            for element in dim.elements:
                if element.children and element.numeric_type is not None and element.numeric_type.kind == "text":
                    raise ModelError(
                        f"Consolidated element '{element.name}' in '{dim.name}' has type text, but totals cannot hold text.",
                        ["fixed(2)", "float"],
                        "Give text only to leaf elements, such as a Comment measure; leave the total untyped or give it a numeric type.",
                    )
                for child, weight in element.children:
                    child_type = dim.elements[child].numeric_type
                    if weight != 0 and child_type is not None and child_type.kind == "text":
                        raise ModelError(
                            f"Text element '{dim.elements[child].name}' sits under '{element.name}' in '{dim.name}' with weight {weight}.",
                            suggestion="Text does not add up. Give it weight 0 (prefix '~') or take it out of the hierarchy.",
                        )
                    if weight != 0 and child_type is not None and child_type.kind == "float":
                        raise ModelError(
                            f"Float element '{dim.elements[child].name}' sits under '{element.name}' in '{dim.name}' with weight {weight}.",
                            suggestion="Ratios and other float measures cannot be summed. Give it weight 0 (prefix '~') or take it out of the hierarchy, and define its totals with an all_levels rule.",
                        )

    def compile_rules(self) -> None:
        from .rules import check_model_cycles, compile_cube_rules, text_stets  # local import avoids a cycle

        # A cube whose rules stet gets a companion cube for the inputs under them (4b.2c), made
        # before any rule compiles, as input(...) in another cube's rule can read it.
        for name in [n for n, c in self.cubes.items() if c.kind == "input"]:
            del self.cubes[name]
        fmt = getattr(self, "format", 0)
        for cube in list(self.cubes.values()):
            if cube.kind == "model" and any(text_stets(t, fmt) for t in cube.rules_text):
                name = input_cube_name(cube.name)
                if normalise(name) in {normalise(n) for n in self.cubes}:
                    raise ModelError(f"Cube '{cube.name}' has rules that stet, whose inputs niisa keeps in '{name}', "
                                     "but the model already has that name.", None, RESERVED_SUGGESTION)
                companion = Cube(name, cube.dims, f"The inputs under the rule cells of {cube.name} that stet.",
                                 [cube.dims[p].name for p in cube.type_dimensions], default_type=str(cube.default_type),
                                 kind="input", of=cube.name)
                companion.added_at = dict(cube.added_at)  # its cells move with the cube's (restructure_cube add)
                companion.removed_at = dict(cube.removed_at)
                self.cubes[name] = companion
        for cube in self.cubes.values():
            cube.rules = compile_cube_rules(self, cube)
        check_model_cycles(self)

    def cube(self, name: str) -> Cube:
        for cname, cube in self.cubes.items():
            if normalise(cname) == normalise(name):
                return cube
        raise ModelError(f"There is no cube '{name}'.", [n for n, c in self.cubes.items() if c.kind != "input" and not c.deleted], "Use one of the model's cubes.")

    def describe(self) -> dict:
        return {
            "model": self.name,
            "description": self.description,
            "dimensions": [d.summary() for d in self.dimensions.values() if not d.deleted],
            "cubes": [
                {
                    "name": c.name,
                    "description": c.description,
                    "dimensions": [d.name for d in c.dims],
                    "rules": [r.text for r in c.rules],
                    **({"rule_descriptions": {r.name: r.description for r in c.rules if r.description}}
                       if any(r.description for r in c.rules) else {}),
                }
                for c in self.cubes.values() if c.kind != "input" and not c.deleted
            ],
        }
