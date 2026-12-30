# SPDX-License-Identifier: AGPL-3.0-only
"""Element grants (security step 1a, docs/security-model.md): who may see and change which
elements of a dimension.

A dimension's grants live in the model document, under the dimension:

    "grants": [{"role": "APAC planners", "element": "APAC", "right": "write"},
               {"role": "Auditors", "subset": "Closed Months", "right": "read"}]

Each grant gives one role a right (none, read or write) on one element or one shared subset
without a data stage (a number changing must not change who can see what). A role names a role
of the server's access store; the model does not check it, since roles live outside the model.
Grants change in a sandbox (save_grant), follow element renames, leave with a deleted element and
come back with it. Step 1a stores and checks them.

Step 1b works out each role's right on every element of a dimension (element_rights), as the
security model says:
- a role with no grant in a dimension is not limited by it;
- once it has one, the dimension is an allow-list for it: an element no grant reaches is none;
- an element named by a grant (or in a granted subset) takes that right; otherwise it takes the
  right of its nearest granted ancestor, through any parent; at the same distance the highest wins;
- a role's rights in different dimensions, and different roles, are combined per cell (step 1c),
  never per dimension.

Step 1c: what a caller sees. The server gives each call its caller's roles (none for a server
admin or a server without an access store, and none for a tool that needs model admin); the call
then runs with a viewer: per dimension where every role is limited, the elements any of them may
read. A name the caller cannot see is refused as unknown, the same answer as a misspelling, close
matches come only from what it can see, and search leaves the rest out."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Callable, Dict, List, Optional, Tuple

from .errors import ModelError
from .model import attribute_dimension_name, closest, normalise

RIGHTS = ("none", "read", "write")
DIMENSION_RIGHTS = ("none", "read", "maintain")  # step 5a/5b: a role's right on a dimension itself
ATTRIBUTE_RIGHTS = ("none", "read")  # step 5a: on an attribute
GRANT_KEYS = ("role", "element", "subset", "attribute", "right")
EXAMPLE = 'Write "grants": [{"role": "APAC planners", "element": "APAC", "right": "write"}].'


VIEWER_KEY = "_viewer_roles"  # hub.rs give_roles: the argument a client may not set
ADMIN_KEY = "_viewer_admin"  # security step 4b: with the roles, when the caller is model admin


class Viewer:
    """What one call's caller may see and change (rights.rs Viewer). seen: per dimension where
    every role is limited, whether any role may read each element (names, search, axes). roles:
    per role, its level (0 none, 1 read, 2 write) per element in each dimension where it is
    limited. A cell's right is worked out per role, then the highest across roles."""

    def __init__(self, seen: Dict[str, List[bool]], roles: List[Dict[str, List[int]]],
                 tables: Optional[List[Dict[str, List["RightsTable"]]]] = None,
                 deciding: Optional[List[Dict[str, List[List[Tuple[int, int]]]]]] = None,
                 hidden: Optional[List[set]] = None):
        self.seen, self.roles = seen, roles
        # per role, the cubes (normalised names) it cannot read: it counts for nothing there
        self.hidden = hidden or [set() for _ in roles]
        # step 5a: per role, the dimensions (normalised names) hidden from it by a right of none
        self.dims_hidden: List[set] = [set() for _ in roles]
        # and per dimension (normalised name), the attributes (normalised) hidden from every role
        self.attrs_hidden: Dict[str, set] = {}
        # security step 4b: per role, per cube (normalised name), its rights rules worked out
        self.tables = tables or [{} for _ in roles]
        # and the cells rights rules read that the role may not write (it is not a decider):
        # per cube, the (position, element) each such reference names
        self.deciding = deciding or [{} for _ in roles]

    def hides_attribute(self, dim_name: str, attribute: str) -> bool:
        return normalise(attribute) in self.attrs_hidden.get(normalise(dim_name), ())

    def hides_dimension(self, name: str) -> bool:
        """Whether every role is kept from the dimension: it is not there for the caller."""
        key = normalise(name)
        return bool(self.roles) and all(key in h for h in self.dims_hidden)

    def hides_cube(self, cube) -> bool:
        """Whether every role is kept from the cube, by a hidden dimension of it (step 5a)."""
        dims = [normalise(d.name) for d in cube.dims]
        return bool(self.roles) and all(any(d in h for d in dims) for h in self.dims_hidden)

    def reads_cube(self, cube) -> bool:
        """Whether some role may read the cube: rights on it, and no dimension of it hidden (step 5c)."""
        key, dims = normalise(cube.name), [normalise(d.name) for d in cube.dims]
        return not self.roles or any(key not in h and not any(d in dh for d in dims) for h, dh in zip(self.hidden, self.dims_hidden))


class RightsTable:
    """A rights rule worked out over every combination of the dimensions it varies over, from
    the committed base (rights.rs RightsTable): the cells of its slice get the level its rule
    gives at their combination; an element past the table (added since) is not lowered."""

    def __init__(self, slice_: List[Tuple[int, List[bool]]], depends: List[int], sizes: List[int], levels: bytes, source=None):
        self.slice, self.depends, self.sizes, self.levels = slice_, depends, sizes, levels
        self.source = source  # the RightsRule, for refusals that quote it (step 4c)

    def level(self, coord) -> int:
        for p, inside in self.slice:
            e = coord[p]
            if e >= len(inside) or not inside[e]:
                return 2
        i = 0
        for p, n in zip(self.depends, self.sizes):
            e = coord[p]
            if e >= n:
                return 2
            i = i * n + e
        return self.levels[i]


VIEWER: ContextVar[Optional[Viewer]] = ContextVar("viewer", default=None)
PRINCIPAL_KEY = "_viewer_principal"  # step 5d: hub.rs give_roles, the caller whose private subsets it sees
# the principal of this call, when its private subsets are its own (None: every subset is seen)
PRINCIPAL: ContextVar[Optional[str]] = ContextVar("principal", default=None)


def sees(dim, e: int) -> bool:
    """Whether the caller of this call may see element e of dim."""
    v = VIEWER.get()
    seen = v.seen.get(normalise(dim.name)) if v else None
    return seen is None or e >= len(seen) or seen[e]


def limited(dim) -> bool:
    v = VIEWER.get()
    return v is not None and normalise(dim.name) in v.seen


def cube_levels(dims, cube_name: Optional[str] = None):
    """Per role, ((position, levels) for the cube's dimensions where the role is limited, its
    rights tables on the cube); None when some role is limited in none of them and has no rights
    rule on the cube (it may write every cell) or nothing is limited."""
    v = VIEWER.get()
    if v is None:
        return None
    key = normalise(cube_name) if cube_name else None
    out = []
    for r, t, dc, h in zip(v.roles, v.tables, v.deciding, v.hidden):
        if key is not None and key in h:
            continue  # this role cannot read the cube: it gives no cell there
        mine = [(p, r[normalise(d.name)]) for p, d in enumerate(dims) if normalise(d.name) in r]
        tables = t.get(key, []) if key else []
        deciding = dc.get(key, []) if key else []
        if not mine and not tables and not deciding:
            return None
        out.append((mine, tables, deciding))
    return out


def cell_level(levels, coord) -> int:
    """A cell's right for the caller: per role the lowest over its limited dimensions, then the
    highest across roles (0 none, 1 read, 2 write)."""
    if levels is None:
        return 2
    best = 0
    for mine, tables, deciding in levels:
        low = 2
        for p, lv in mine:
            e = coord[p]
            x = lv[e] if e < len(lv) else 2
            if x < low:
                low = x
                if low == 0:
                    break
        for t in tables if low else ():  # security step 4b: a rights rule only lowers
            x = t.level(coord)
            if x < low:
                low = x
                if low == 0:
                    break
        if low == 2 and any(all(coord[p] in inside for p, inside in cells) for cells, _ in deciding):
            low = 1  # a cell a rights rule reads: its deciders write it, the role reads it
        if low > best:
            best = low
            if best == 2:
                break
    return best


def seen_names(dim) -> List[str]:
    """A dimension's live element names the caller can see."""
    return [e.name for e in dim.elements if not e.deleted and sees(dim, e.id)]


def first_seen(dim) -> int:
    """The first live element the caller can see (0 when none): where a read pins an empty axis."""
    return next((e.id for e in dim.elements if not e.deleted and sees(dim, e.id)), 0)


def _times(a, b):
    w = a * b
    return int(w) if not isinstance(w, int) and w.denominator == 1 else w


def seen_parents(dim, eid: int) -> List[Tuple[int, object]]:
    """Element eid's nearest readable ancestors, through hidden ones, each with the weight eid adds
    into it (the product along the path): where a caller's outline or export places eid."""
    out: List[Tuple[int, object]] = []

    def up(e: int, w) -> None:
        for p, pw in dim.elements[e].parents:
            if dim.elements[p].deleted:
                continue
            if sees(dim, p):
                out.append((p, _times(w, pw)))
            else:
                up(p, _times(w, pw))

    up(eid, 1)
    return out


def seen_outline(dim, root: int) -> List[Tuple[int, int, object]]:
    """A hierarchy as the caller sees it, as (depth, element, weight) lines: a hidden element is
    left out and its children take its place, their weights multiplied through it; under a hidden
    root its readable tops stand at depth 0."""
    lines: List[Tuple[int, int, object]] = []

    def walk(e: int, depth: int, w) -> None:
        if not sees(dim, e):
            for c, cw in dim.elements[e].children:
                walk(c, depth, _times(w, cw) if depth else 1)
            return
        lines.append((depth, e, w))
        for c, cw in dim.elements[e].children:
            walk(c, depth + 1, cw)

    walk(root, 0, 1)
    return lines


def resolve_seen(dim, name: str):
    """dim.resolve for a name the caller gives: one it cannot see is refused as unknown."""
    if hidden_alias(dim, name):
        names = seen_names(dim)
        raise ModelError(f"'{name}' is not an element of dimension '{dim.name}'.", closest(name, names) or names[:10],
                         "Use one of the closest matches above, or search_elements to find the right name.")
    if not limited(dim):
        return dim.resolve(name)
    el = dim.resolve(name) if dim.has(name) else None
    if el is not None and sees(dim, el.id):
        return el
    names = seen_names(dim)
    raise ModelError(f"'{name}' is not an element of dimension '{dim.name}'.", closest(name, names) or names[:10],
                     "Use one of the closest matches above, or search_elements to find the right name.")


def why_not_written(levels, coord):
    """security step 4c: what keeps a cell the caller may not write from being written, when a
    rights rule does: ("rule", RightsTable, level) for the first role whose rights rule lowers it
    below its grants, else ("deciding", RightsRule) for the first role kept from a cell a rights
    rule reads. None when grants alone decide."""
    if levels is None:
        return None
    for mine, tables, _ in levels:
        low = 2
        for p, lv in mine:
            e = coord[p]
            low = min(low, lv[e] if e < len(lv) else 2)
        for t in tables:
            x = t.level(coord)
            if x < low:
                return ("rule", t, x)
    for mine, _, deciding in levels:
        low = min((lv[coord[p]] if coord[p] < len(lv) else 2 for p, lv in mine), default=2)
        if low == 2:
            for cells, source in deciding:
                if all(coord[p] in inside for p, inside in cells):
                    return ("deciding", source)
    return None


def viewer(dims, grants_of: Callable, members_for: Callable, roles: List[str],
           tables_for: Optional[Callable[[str], Dict[str, List[RightsTable]]]] = None,
           deciding_for: Optional[Callable[[str], Dict[str, List[List[Tuple[int, int]]]]]] = None,
           hidden: Optional[List[List[str]]] = None) -> Optional[Viewer]:
    """rights.rs viewer: each role's levels where it is limited, and per dimension where every
    role is limited whether any may read each element. None when some role is limited nowhere
    (that role may see and write everything), or there are no roles."""
    seen: Dict[str, List[bool]] = {}
    per_role: List[Dict[str, List[int]]] = [{} for _ in roles]
    hidden_dims: List[set] = [set() for _ in roles]
    attrs_hidden: Dict[str, set] = {}
    by_name = {normalise(d.name): d for d in dims}
    for dim in dims:
        grants = grants_of(dim)
        if not grants:
            continue
        key = normalise(dim.name)
        any_seen, every = [False] * len(dim.elements), True
        for i, role in enumerate(roles):
            if dimension_right(grants, role) == 0:
                hidden_dims[i].add(key)
            rights = element_rights(dim, grants, role, members_for(dim))
            if rights is None:
                every = False
                continue
            levels = [r[0] for r in rights]
            per_role[i][key] = levels
            for e, x in enumerate(levels):
                any_seen[e] = any_seen[e] or x >= 1
        if every:
            seen[key] = any_seen
        # step 5a: attributes hidden from a role; its cells of the attribute cube give nothing there
        mine_hidden = [{normalise(str(g["attribute"])) for _, g in role_grants(grants, role) if "attribute" in g and g["right"] == "none"}
                       for role in roles]
        if any(mine_hidden):
            common = set.intersection(*mine_hidden)
            if common:
                attrs_hidden[key] = common
            ad = by_name.get(normalise(attribute_dimension_name(dim.name)))
            if ad is not None:
                akey, a_seen = normalise(ad.name), [False] * len(ad.elements)
                for i, h in enumerate(mine_hidden):
                    if h:
                        per_role[i][akey] = [0 if normalise(e.name) in h else 2 for e in ad.elements]
                        for e, x in enumerate(per_role[i][akey]):
                            a_seen[e] = a_seen[e] or x >= 1
                if all(mine_hidden):
                    seen[akey] = a_seen
    tables = [tables_for(role) if tables_for else {} for role in roles]
    deciding = [deciding_for(role) if deciding_for else {} for role in roles]
    hid = [{normalise(c) for c in h} for h in (hidden or [])] + [set()] * (len(roles) - len(hidden or []))
    if not roles or any(not r and not t and not d and not h for r, t, d, h in zip(per_role, tables, deciding, hid)):
        return None
    v = Viewer(seen, per_role, tables, deciding, hid)
    v.dims_hidden = hidden_dims
    v.attrs_hidden = attrs_hidden
    return v


def hides_attribute(dim_name: str, attribute: str) -> bool:
    """Whether the call's caller may not see the attribute (step 5a)."""
    v = VIEWER.get()
    return v is not None and v.hides_attribute(dim_name, attribute)


def hidden_alias(dim, name: str) -> bool:
    """Whether `name` names an element of `dim` only through aliases the caller may not see: such a
    name is refused as unknown, so a guess cannot confirm a value (step 5a)."""
    v = VIEWER.get()
    if v is None or not v.attrs_hidden.get(normalise(dim.name)):
        return False
    key = normalise(name)
    if key in dim._by_name or key not in dim.attr_aliases:
        return False
    eid = dim.attr_aliases[key]
    attrs = [a for a, x in dim.alias_values.get(eid, {}).items() if normalise(x) == key]
    return bool(attrs) and all(v.hides_attribute(dim.name, a) for a in attrs)


def hides_dimension(name: str) -> bool:
    """Whether the call's caller may not see the dimension at all (step 5a)."""
    v = VIEWER.get()
    return v is not None and v.hides_dimension(name)


def hides_cube(cube) -> bool:
    """Whether the call's caller may not see the cube at all: a dimension of it hidden from every
    role (step 5a)."""
    v = VIEWER.get()
    return v is not None and v.hides_cube(cube)


def reads_cube(cube) -> bool:
    """Whether the call's caller may read the cube (step 5c): a rule or subset that reads one it
    may not is not shown."""
    v = VIEWER.get()
    return v is None or v.reads_cube(cube)


def grant_on(grant: dict) -> dict:
    """What a grant is on, as given: {"element": name}, {"subset": name}, {"attribute": name}, or
    {} for a grant on the dimension itself (security step 5a)."""
    for kind in ("element", "subset", "attribute"):
        if kind in grant:
            return {kind: grant[kind]}
    return {}


def grant_target(grant: dict) -> tuple:
    """What a grant is on, normalised: ("element", name), ("subset", name) or ("dimension", "")."""
    on = grant_on(grant)
    if not on:
        return ("dimension", "")
    kind, name = next(iter(on.items()))
    return (kind, normalise(str(name)))


def same_target(a: dict, b: dict) -> bool:
    return grant_target(a) == grant_target(b)


def dimension_right(grants: List[dict], role: str) -> Optional[int]:
    """A role's right on the dimension itself (step 5a): 0 none, 1 read, 2 maintain (step 5b), or
    None (no such grant)."""
    for _, g in role_grants(grants, role):
        if not grant_on(g):
            return DIMENSION_RIGHTS.index(g["right"])
    return None


def element_level(dim, e: int) -> int:
    """The caller's right on element `e` of `dim` from its grants: per role its level (2 where the
    role is not limited in the dimension), the highest across roles (step 5b)."""
    v = VIEWER.get()
    if v is None:
        return 2
    key = normalise(dim.name)
    return max((r[key][e] if key in r and e < len(r[key]) else 2) for r in v.roles) if v.roles else 2


def limited_anywhere(dim) -> bool:
    """Whether some role of the caller is limited by grants in `dim` (step 5b)."""
    v = VIEWER.get()
    return v is not None and any(normalise(dim.name) in r for r in v.roles)


def check_grants(model, dim, spec: object) -> List[dict]:
    """A dimension's grants, checked: each as {"role", "element" or "subset", "right"}, with the
    element's or subset's name as the model has it."""
    if spec is None:
        return []
    if not isinstance(spec, list):
        raise ModelError(f"Dimension '{dim.name}' has \"grants\" that is not a list.", None, EXAMPLE)
    out: List[dict] = []
    seen: Dict[tuple, int] = {}
    for i, g in enumerate(spec, 1):
        what = f"Grant {i} of '{dim.name}'"
        if not isinstance(g, dict):
            raise ModelError(f"{what} is not an object.", list(GRANT_KEYS), EXAMPLE)
        for key in g:
            if key not in GRANT_KEYS:
                raise ModelError(f"{what} has an unknown key '{key}'.", closest(str(key), GRANT_KEYS) or list(GRANT_KEYS),
                                 "Fix the key's name, or leave it out.")
        role = g.get("role")
        if not isinstance(role, str) or not role.strip():
            raise ModelError(f"{what} has no role.", None, "Give the name of a role of the server's access store, such as \"role\": \"APAC planners\".")
        role = " ".join(role.split())
        has_e, has_s, has_a = "element" in g, "subset" in g, "attribute" in g
        if has_e + has_s + has_a > 1:
            raise ModelError(f"{what} names more than one of an element, a subset and an attribute: give one of them, or none for a right on the dimension.",
                             ["element", "subset", "attribute"], EXAMPLE)
        right = g.get("right")
        if has_a:  # step 5a: a right on an attribute
            if right not in ATTRIBUTE_RIGHTS:
                raise ModelError(f"{what} is on an attribute and gives right {right!r}, which is not one of none, read.", list(ATTRIBUTE_RIGHTS),
                                 "Give none (the attribute hidden) or read; writing attribute values follows the dimension.")
            live = dim.live_attributes()
            a = next((x for x in live if normalise(x) == normalise(str(g["attribute"]))), None)
            if a is None:
                raise ModelError(f"{what} names attribute '{g['attribute']}', which '{dim.name}' does not have.", closest(str(g["attribute"]), live) or live,
                                 "Name one of its attributes.")
            target: dict = {"attribute": a}
        elif not has_e and not has_s:  # step 5a: a right on the dimension itself
            if right not in DIMENSION_RIGHTS:
                raise ModelError(f"{what} is on the dimension itself and gives right {right!r}, which is not one of none, read, maintain.", list(DIMENSION_RIGHTS),
                                 "Give none (the dimension and its cubes hidden), read, or maintain (change its elements), or name an element or a subset.")
            target: dict = {}
        elif right not in RIGHTS:
            raise ModelError(f"{what} gives right {right!r}, which is not one of none, read, write.", list(RIGHTS),
                             "Give none (hidden), read or write.")
        if has_a or (not has_e and not has_s):
            pass
        elif has_e:
            from .subsets import _element  # local import avoids a cycle
            target = {"element": dim.elements[_element(dim, g["element"], f"grant {i} of '{dim.name}'")].name}
        else:
            given = " ".join(str(g["subset"]).split())
            s = next((s for n, s in dim.subsets.items() if normalise(n) == normalise(given)), None)
            names = [n for n, s in dim.subsets.items() if getattr(s, "scope", "shared") == "shared"]
            if s is None:
                raise ModelError(f"{what} names subset '{given}', which '{dim.name}' does not have.", closest(given, names) or names[:10],
                                 "Name one of its subsets, or save the subset first.")
            if getattr(s, "scope", "shared") != "shared":
                raise ModelError(f"{what} names subset '{s.name}', which is private: a private subset cannot carry rights.", None,
                                 "Grant to an element, or to a shared subset.")
            if s.data is not None:
                raise ModelError(f"{what} names subset '{s.name}', which has a data stage: a number changing must not change who can see what.", None,
                                 "Grant to an element, or to a subset without a data stage.")
            target = {"subset": s.name}
        key = (normalise(role), *grant_target(target))
        if key in seen:
            on = f"{next(iter(target))} '{next(iter(target.values()))}'" if target else "the dimension itself"
            raise ModelError(f"Dimension '{dim.name}' gives role '{role}' a right on {on} twice (grants {seen[key]} and {i}).", None,
                             "Keep one grant for each role and element or subset, and one on the dimension.")
        seen[key] = i
        out.append({"role": role, **target, "right": right})
    return out


LEVEL = {"none": 0, "read": 1, "write": 2}


def role_grants(grants: List[dict], role: str) -> List[Tuple[int, dict]]:
    """The grants of one role (names compared normalised), with their places in the list."""
    key = normalise(" ".join(str(role).split()))
    return [(i, g) for i, g in enumerate(grants) if normalise(str(g.get("role", ""))) == key]


def element_rights(dim, grants: List[dict], role: str, members_of: Callable[[str], List[int]]
                   ) -> Optional[List[Tuple[int, Optional[int], Optional[int]]]]:
    """Each element's right for one role in one dimension (security step 1b), or None where the
    role has no grant in the dimension (not limited by it). An element's entry is (level, grant,
    from): level 0 none, 1 read, 2 write; grant the place in the dimension's grants list of the
    grant that decides it (None: no grant reaches it); from the granted ancestor it inherits
    from (None: named directly, or not reached). members_of(subset name) gives a subset's members."""
    mine = role_grants(grants, role)
    whole = next(((i, g) for i, g in mine if not grant_on(g)), None)
    if whole is not None and whole[1]["right"] == "none":  # step 5a: the dimension hidden from the role
        return [(0, whole[0], None) for _ in dim.elements]
    mine = [(i, g) for i, g in mine if "element" in g or "subset" in g]  # a read on the dimension, or an attribute right, limits no element
    if not mine:
        return None
    direct: Dict[int, Tuple[int, int]] = {}  # element id -> (level, grant)
    for i, g in mine:
        if "element" in g:
            ids = [dim.resolve(g["element"]).id]
        else:
            ids = members_of(g["subset"])
        level = LEVEL[g["right"]]
        for e in ids:
            if e not in direct or level > direct[e][0]:
                direct[e] = (level, i)
    n = len(dim.elements)
    best: List[Optional[Tuple[int, int, Optional[int], Optional[int]]]] = [None] * n  # (distance, level, grant, from)
    far = (n + 1, 0, None, None)
    for start in range(n):
        if best[start] is not None:
            continue
        stack = [start]
        while stack:
            e = stack[-1]
            if best[e] is not None:
                stack.pop()
                continue
            el = dim.elements[e]
            if el.deleted:
                best[e] = far
                stack.pop()
                continue
            if e in direct:
                level, i = direct[e]
                best[e] = (0, level, i, None)
                stack.pop()
                continue
            waiting = [p for p, _ in el.parents if best[p] is None]
            if waiting:
                stack.extend(waiting)
                continue
            pick = far
            for p, _ in el.parents:
                d, level, i, frm = best[p]
                if i is None:
                    continue
                cand = (d + 1, level, i, p if frm is None else frm)
                if cand[0] < pick[0] or (cand[0] == pick[0] and cand[1] > pick[1]):
                    pick = cand
            best[e] = pick
            stack.pop()
    return [(b[1], b[2], b[3]) for b in best]
