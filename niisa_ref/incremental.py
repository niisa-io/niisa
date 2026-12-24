# SPDX-License-Identifier: AGPL-3.0-only
"""Incremental engine prototype: the design doc's maintenance logic, in Python, for testing.

This is not fast. It exists so that the hard part of the engine, keeping stored and cached values
correct as cells change, can be built and attacked with tests before any Rust is written. Every
behaviour is checked against the reference Evaluator, which recomputes from scratch.

What it maintains, following the design doc:

- Leaf store. Input cells, and rule-driven base cells (cells calculated by a rule at leaf level),
  which are materialised: stored like inputs and recomputed only when one of their inputs changes.
- Stored totals. Consolidated cells are computed on first read, kept as exact sums, and then
  updated by deltas whenever a leaf under them changes. They are never recomputed from scratch.
- Cached rule results at total level (all_levels rules, such as margin %). Each records which
  chunks it read and the sequence number it was computed at; a read recomputes it only if one of
  those chunks has changed since. Chunks are groups of cells keyed by chosen dimensions.
- Rule cells. For each rule, the set of leaf cells it may make non-empty. A cell joins when one
  of the rule's driver inputs becomes non-empty and leaves when all of them are empty, which is
  what other engines ask modellers to declare by hand.

A write updates the leaf store, pushes the change into stored totals, records the chunk change,
and finds every rule-driven cell that reads the changed cell (directly, through a total that
contains it, or from another cube). Those cells are recomputed in rule dependency order, and each
one that changes is propagated the same way, until nothing is left to do.
"""

from __future__ import annotations

import bisect
import heapq
import itertools
import math
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from .functions import LAZY, REGISTRY, driver_under, is_allocate
from .evaluator import DECIMAL_CONTEXT, ZERO, Output, Value, coerce, condition_tree, rule_condition, tree_drivers
from .model import Coord, Cube, Model, NumericType, wadd, wmul
from .rules import (BinOp, Call, DateOf, Elem, Leaves, Lookup, Neg, Num, Parent, Ref, Rule, Stet, TextIs, date_value, element_named,
                    rule_dependencies, stets, text_matches)

Region = Tuple[str, Tuple[FrozenSet[int], ...]]  # (cube name, allowed leaves per chunk dimension)
RuleKey = Tuple[str, str]  # (cube name, rule name)


@dataclass
class _Cached:
    value: Value
    seq: int
    footprint: FrozenSet[Region]


class IncrementalEngine:
    def __init__(self, model: Model, data: Optional[Mapping[str, Mapping[Coord, Decimal]]] = None,
                 chunk_dims: Optional[Mapping[str, Sequence[str]]] = None, driver_choice: str = "cheapest") -> None:
        """chunk_dims maps a cube name to the dimensions that key its chunks (default: its first two).
        driver_choice picks which side of a product drives rule cells: 'cheapest', 'first' or 'last'.
        Every choice is correct; tests use all three."""
        if driver_choice not in ("cheapest", "first", "last"):
            raise ValueError("driver_choice must be 'cheapest', 'first' or 'last'.")
        self.model = model
        self.driver_choice = driver_choice
        self.leaf: Dict[str, Dict[Coord, Decimal]] = {c: {} for c in model.cubes}
        self.inputs: Dict[str, Set[Coord]] = {c: set() for c in model.cubes}
        self.totals: Dict[str, Dict[Coord, Decimal]] = {c: {} for c in model.cubes}
        self.cached: Dict[str, Dict[Coord, _Cached]] = {c: {} for c in model.cubes}
        self.rule_cells: Dict[RuleKey, Set[Coord]] = {}
        self.seq = 0
        self.change_log: List[Tuple[int, str, Tuple[int, ...]]] = []
        self.stats: Counter = Counter()
        self._frames: List[Set[Region]] = []
        self._dirty: List[Tuple[int, int, str, Coord]] = []
        self._pending: Set[Tuple[str, Coord]] = set()

        self.chunk_pos: Dict[str, List[int]] = {}
        for cube in model.cubes.values():
            names = list(chunk_dims[cube.name]) if chunk_dims and cube.name in chunk_dims else [d.name for d in cube.dims[:2]]
            self.chunk_pos[cube.name] = [cube.dim_index(n) for n in names]

        self.drivers: Dict[RuleKey, List[Ref]] = {}
        for cube in model.cubes.values():
            for rule in cube.rules:
                self.rule_cells[(cube.name, rule.name)] = set()
                self.drivers[(cube.name, rule.name)] = self._choose_drivers(cube, rule, rule.expr) or []
        self.rank = self._rank_rules()
        # Every reference, indexed by the cube it reads: (rule's cube, rule, reference, is a driver).
        self.refs_into: Dict[str, List[Tuple[Cube, Rule, Ref, bool]]] = {c: [] for c in model.cubes}
        for cube in model.cubes.values():
            for rule in cube.rules:
                drivers = self.drivers[(cube.name, rule.name)]
                for ref in rule.refs:
                    self.refs_into[ref.cube.name].append((cube, rule, ref, any(ref is d for d in drivers)))  # type: ignore[union-attr]
        # A rule of constants alone covers every leaf of its target, whatever the data (4b.0).
        for cube in model.cubes.values():
            for rule in cube.rules:
                if rule.level != "totals_only" and condition_tree(rule.expr) is None:
                    fans = [self._fan(cube, rule, p) for p in range(len(cube.dims))]
                    for t in itertools.product(*fans):
                        if self._winning(cube, t) is rule:
                            self.rule_cells[(cube.name, rule.name)].add(t)
                            self._pending.add((cube.name, t))
                            heapq.heappush(self._dirty, (self.rank[(cube.name, rule.name)], self.seq, cube.name, t))
        with localcontext(DECIMAL_CONTEXT):
            self._drain()

        data = model.initial_data(data or {})
        if data:
            # Attribute values first: rules look elements up through them, and a rule cell worked
            # out before its lookup's value is there stays empty (Nov 30: a sandbox that loaded a
            # dimension's attributes, then added a cube reading them, read nothing).
            order = sorted(data, key=lambda n: model.cube(n).kind != "attribute")
            for cube_name in order:
                cells = data[cube_name]
                cube = model.cube(cube_name)
                filling = getattr(cube, "filling", False)
                cube.filling = filling or cube.kind == "link"  # a link's cells come from its source, as the server filled them (4b.5)
                try:
                    for coord, value in sorted(cells.items()):
                        self.write(cube_name, coord, value)
                finally:
                    cube.filling = filling
            self.stats.clear()

    # ----- setup ------------------------------------------------------------------------
    def _fan(self, cube: Cube, rule: Rule, pos: int) -> List[int]:
        dim = cube.dims[pos]
        allowed = rule.target_sets.get(pos)
        return sorted(e for e in (allowed if allowed is not None else dim.leaf_ids) if dim.is_leaf(e))

    @staticmethod
    def _fan_positions(cube: Cube, ref: Ref) -> List[int]:
        """Positions of the rule's cube a driver cell fans out over: the dimensions a same-cube
        reference names; for another cube, every dimension it does not carry over (4b.0)."""
        if ref.same_cube:
            return list(ref.overrides) + list(ref.lookups)
        carried = {mine for theirs, mine in ref.shared if theirs not in ref.overrides}
        return [p for p in range(len(cube.dims)) if p not in carried]

    def _fan_size(self, cube: Cube, rule: Rule, ref: Ref) -> int:
        size = 1
        for pos in self._fan_positions(cube, ref):
            size *= len(self._fan(cube, rule, pos))
        return size

    def _choose_drivers(self, cube: Cube, rule: Rule, node) -> Optional[List[Ref]]:
        """References such that a non-empty result needs at least one of them non-empty
        (condition_tree: same-cube ones, else other cubes'); None for a rule of constants alone."""
        found = condition_tree(node)
        if found is None:
            return None
        held = [rule.stet_ref] if rule.stet_ref is not None else []  # a held input makes the cell (4b.2c)

        def pick(lists):
            if self.driver_choice == "first":
                return lists[0]
            if self.driver_choice == "last":
                return lists[-1]
            return min(lists, key=lambda refs: sum(self._fan_size(cube, rule, r) for r in refs))

        return tree_drivers(found[1], pick) + held

    def _rank_rules(self) -> Dict[RuleKey, int]:
        """Global rule order: a rule ranks after every rule whose cells it may read, across cubes."""
        deps: Dict[RuleKey, List[RuleKey]] = {}
        for cube in self.model.cubes.values():
            same = rule_dependencies(cube, cube.rules)
            for rule in cube.rules:
                key = (cube.name, rule.name)
                deps[key] = [(cube.name, n) for n in same[rule.name]]
                for ref in rule.refs:
                    if ref.same_cube:
                        continue
                    other = ref.cube
                    region = {p: other.dims[p].descendants(e) for p, e in ref.overrides.items()}  # type: ignore[union-attr]
                    for target in other.rules:  # type: ignore[union-attr]
                        if all(p not in target.target_sets or (s & target.target_sets[p]) for p, s in region.items()):
                            deps[key].append((other.name, target.name))  # type: ignore[union-attr]
        order: Dict[RuleKey, int] = {}
        seen: Set[RuleKey] = set()

        def visit(key: RuleKey) -> None:
            if key in seen:
                return
            seen.add(key)
            for dep in deps[key]:
                visit(dep)
            order[key] = len(order)

        for key in deps:
            visit(key)
        return order

    # ----- helpers ----------------------------------------------------------------------
    def _winning(self, cube: Cube, coord: Coord) -> Optional[Rule]:
        leaf = cube.is_leaf_coord(coord)
        for rule in cube.rules:
            if rule.matches(coord, leaf):
                return rule
        return None

    def _chunk_key(self, cube: Cube, coord: Coord) -> Tuple[int, ...]:
        return tuple(coord[p] for p in self.chunk_pos[cube.name])

    def _record(self, cube: Cube, coord: Coord) -> None:
        if self._frames:
            if cube.kind == "attribute":
                # Every element is its own cell there (totals too), so the read covers just it.
                region = tuple(frozenset([coord[p]]) for p in self.chunk_pos[cube.name])
            else:
                region = tuple(cube.dims[p].leaf_set_under(coord[p]) for p in self.chunk_pos[cube.name])
            self._frames[-1].add((cube.name, region))

    def _ref_target(self, ref: Ref, coord: Coord) -> Optional[Coord]:
        """The cell a reference reads; None where a lookup names no element (4b.3a)."""
        if ref.same_cube:
            cell = list(coord)
        else:
            cell = [0] * len(ref.cube.dims)  # type: ignore[union-attr]
            for ref_pos, my_pos in ref.shared:
                cell[ref_pos] = coord[my_pos]
        for pos, eid in ref.overrides.items():
            cell[pos] = eid
        for pos, node in ref.lookups.items():
            eid = self._lookup(node, ref.cube.dims[pos], coord)  # type: ignore[union-attr]
            if eid is None:
                return None
            cell[pos] = eid
        return tuple(cell)

    def _lookup(self, node, dim, coord: Coord) -> Optional[int]:
        if isinstance(node, Parent):
            return node.of.get(coord[node.pos])  # type: ignore[index]
        return element_named(dim, self._read(node.cube, self._ref_target(node, coord)))

    # ----- reads ------------------------------------------------------------------------
    def _read(self, cube: Cube, coord: Optional[Coord]) -> Value:
        if coord is None:
            return None
        if cube.is_leaf_coord(coord):
            self._record(cube, coord)
            return self.leaf[cube.name].get(coord)
        rule = self._winning(cube, coord)
        if rule is not None:
            return self._cached_rule_value(cube, coord, rule)
        return self._plain_total(cube, coord)

    def _stets(self, rule: Rule, cube: Cube, coord: Coord) -> bool:
        return rule.stet_ref is not None and stets(rule.expr, lambda n: self._eval(n, cube, coord))

    def stets_at(self, cube_name: str, coord: Coord) -> Optional[Rule]:
        """The rule that stets at the cell (4b.2c), or None."""
        cube = self.model.cube(cube_name)
        rule = self._winning(cube, coord)
        with localcontext(DECIMAL_CONTEXT):
            return rule if rule is not None and self._stets(rule, cube, coord) else None

    def input_cells(self) -> Dict[str, Dict[Coord, object]]:
        """Every input by cube, those held under rules that stet (4b.2c) under their own cube."""
        return self.model.unrouted({n: {k: self.leaf[n][k] for k in self.inputs[n]} for n in self.inputs})

    def stored_input(self, cube_name: str, coord: Coord) -> Value:
        """The input written to a cell: held under a rule that stets, or an ordinary one."""
        where = self.model.route(cube_name, coord)
        return self.leaf[where].get(coord) if coord in self.inputs[where] else None

    def _leaves(self, node, coord: Coord) -> Decimal:
        """avgleaves, countleaves, lastleaf (rules.py Leaves): the stored leaves under the cell
        the reference points at, exact (weights as the hierarchy gives them); empty for none."""
        cube = node.ref.cube
        target = self._ref_target(node.ref, coord)
        if target is None:
            return ZERO
        store = self.leaf[cube.name]
        self._record(cube, target)  # the leaves under it: a change there invalidates a cached value
        if node.fn == "last":
            dim, e = cube.dims[node.pos], target[node.pos]
            while dim.elements[e].children:
                e = dim.elements[e].children[-1][0]
            target = tuple(e if p == node.pos else x for p, x in enumerate(target))
            if cube.is_leaf_coord(target):
                value = store.get(target)
                return value if isinstance(value, Decimal) else ZERO
            return self._sum_leaves(cube, target)
        weights = [dim.leaves_under(e) for dim, e in zip(cube.dims, target)]
        count = sum(1 for k, v in store.items() if isinstance(v, Decimal) and v != 0 and all(weights[p].get(x) for p, x in enumerate(k)))
        if node.fn == "count":
            return Decimal(count)
        if count == 0:
            return ZERO
        with localcontext(DECIMAL_CONTEXT):
            return self._sum_leaves(cube, target) / count

    def _plain_total(self, cube: Cube, coord: Coord) -> Value:
        numeric_type = cube.cell_type(coord)
        if numeric_type.kind in ("float", "text"):
            return None
        self._record(cube, coord)
        totals = self.totals[cube.name]
        if coord not in totals:
            totals[coord] = self._sum_leaves(cube, coord)
            self.stats["total_computed"] += 1
        else:
            self.stats["total_hit"] += 1
        return coerce(totals[coord], numeric_type)

    def _sum_leaves(self, cube: Cube, coord: Coord) -> Decimal:
        weights = [dim.leaves_under(e) for dim, e in zip(cube.dims, coord)]
        store = self.leaf[cube.name]
        size = 1
        for w in weights:
            size *= len(w)
        total = ZERO
        if size <= len(store):
            for combo in itertools.product(*(list(w.items()) for w in weights)):
                value = store.get(tuple(e for e, _ in combo))
                if value and not isinstance(value, str):
                    factor = 1
                    for _, w in combo:
                        factor *= w
                    total = wadd(total, wmul(value, factor))
        else:
            for leaf, value in store.items():
                if isinstance(value, str):
                    continue  # text sits under totals only with weight 0
                factor = 1
                for pos, w in enumerate(weights):
                    x = w.get(leaf[pos])
                    if x is None:
                        break
                    factor *= x
                else:
                    total = wadd(total, wmul(value, factor))
        return total

    def _cached_rule_value(self, cube: Cube, coord: Coord, rule: Rule) -> Value:
        entry = self.cached[cube.name].get(coord)
        if entry is not None and self._still_valid(entry):
            self.stats["cache_hit"] += 1
            if self._frames:
                self._frames[-1] |= entry.footprint
            return entry.value
        self.stats["cache_miss" if entry is None else "cache_invalidated"] += 1
        self._frames.append(set())
        try:
            if self._stets(rule, cube, coord):
                value = self._plain_total(cube, coord)  # stet at a total: it consolidates (4b.2c)
            else:
                value = coerce(self._eval(rule.expr, cube, coord), cube.cell_type(coord))
        finally:
            footprint = frozenset(self._frames.pop())
        self.cached[cube.name][coord] = _Cached(value, self.seq, footprint)
        if self._frames:
            self._frames[-1] |= footprint
        return value

    def _still_valid(self, entry: _Cached) -> bool:
        """Valid if no chunk in the entry's footprint changed after it was computed."""
        start = bisect.bisect_right(self.change_log, (entry.seq, "￿", ()))
        for _, cube_name, key in self.change_log[start:]:
            for region_cube, region in entry.footprint:
                if region_cube == cube_name and all(k in allowed for k, allowed in zip(key, region)):
                    return False
        return True

    def _eval(self, node, cube: Cube, coord: Coord) -> Decimal:
        if isinstance(node, Num):
            return node.value
        if isinstance(node, Ref):
            return self._read(node.cube, self._ref_target(node, coord)) or ZERO  # type: ignore[arg-type]
        if isinstance(node, BinOp):
            left, right = self._eval(node.left, cube, coord), self._eval(node.right, cube, coord)
            return left + right if node.op == "+" else left - right if node.op == "-" else left * right
        if isinstance(node, Neg):
            return -self._eval(node.operand, cube, coord)
        if isinstance(node, Elem):
            return Decimal(coord[node.pos] if node.eid is None else node.eid)
        if isinstance(node, Parent):
            return Decimal(node.of.get(coord[node.pos], -1))  # type: ignore[index]
        if isinstance(node, Lookup):
            eid = self._lookup(node.node, cube.dims[node.pos], coord)
            return Decimal(-1 if eid is None else eid)
        if isinstance(node, TextIs):
            return Decimal(text_matches(self._read(node.ref.cube, self._ref_target(node.ref, coord)), node))  # type: ignore[arg-type]
        if isinstance(node, DateOf):
            return date_value(self._read(node.ref.cube, self._ref_target(node.ref, coord)))  # type: ignore[arg-type]
        if isinstance(node, Leaves):
            return self._leaves(node, coord)
        if isinstance(node, Stet):
            raise AssertionError("stet is reached only where the rule stets, which callers check first")
        if node.name in LAZY:
            return LAZY[node.name](lambda n: self._eval(n, cube, coord), node.args)
        f = REGISTRY[node.name]
        args = [self._eval(a, cube, coord) for a in node.args]
        if f.takes_elements:
            return ZERO if any(a < 0 for a in args) else f.evaluate(args, cube.dims[node.args[0].pos])
        return f.evaluate(args)

    # ----- writes -----------------------------------------------------------------------
    def _set_leaf(self, cube: Cube, coord: Coord, new: Value) -> None:
        store = self.leaf[cube.name]
        old = store.get(coord)
        if old == new:
            return
        if new is None:
            del store[coord]
        else:
            store[coord] = new
        self.seq += 1
        self.change_log.append((self.seq, cube.name, self._chunk_key(cube, coord)))
        if not (isinstance(new, str) or isinstance(old, str)):
            self._push_delta(cube, coord, (new or ZERO) - (old or ZERO))  # text has no totals
        self._schedule_dependents(cube, coord)  # rules read text through lookups (4b.3a)

    def _push_delta(self, cube: Cube, coord: Coord, delta: Decimal) -> None:
        """Add the change, times each weight, to every stored total above the leaf."""
        totals = self.totals[cube.name]
        if not totals:
            return
        ancestors = [dim.ancestor_weights(e) for dim, e in zip(cube.dims, coord)]
        size = 1
        for a in ancestors:
            size *= len(a)
        if size <= len(totals):
            for combo in itertools.product(*(list(a.items()) for a in ancestors)):
                key = tuple(e for e, _ in combo)
                if key in totals:
                    factor = 1
                    for _, w in combo:
                        factor *= w
                    totals[key] = wadd(totals[key], wmul(delta, factor))
                    self.stats["delta_push"] += 1
        else:
            for key in totals:
                factor = 1
                for pos, a in enumerate(ancestors):
                    x = a.get(key[pos])
                    if x is None:
                        break
                    factor *= x
                else:
                    totals[key] = wadd(totals[key], wmul(delta, factor))
                    self.stats["delta_push"] += 1

    def _schedule_dependents(self, changed_cube: Cube, c: Coord) -> None:
        """Mark every rule-driven leaf cell that reads leaf c, directly or through a total."""
        for cube, rule, ref, is_driver in self.refs_into[changed_cube.name]:
            if not all(c[p] in changed_cube.dims[p].leaf_set_under(e) for p, e in ref.overrides.items()):
                continue
            fixed: Dict[int, int] = {}
            fan_pos: List[int] = []
            shared = {mine: theirs for theirs, mine in ref.shared}
            for pos in range(len(cube.dims)):
                if ref.same_cube:
                    if pos in ref.overrides or pos in ref.lookups:  # a lookup reads any element (4b.3a)
                        fan_pos.append(pos)
                    else:
                        fixed[pos] = c[pos]
                elif pos in shared:
                    fixed[pos] = c[shared[pos]]
                else:
                    fan_pos.append(pos)
            if any(p in rule.target_sets and e not in rule.target_sets[p] for p, e in fixed.items()):
                continue
            fans = [self._fan(cube, rule, p) for p in fan_pos]
            key = (cube.name, rule.name)
            cells = self.rule_cells[key]
            size = 1
            for f in fans:
                size *= len(f)
            if is_driver or size <= len(cells):
                candidates = []
                base = [0] * len(cube.dims)
                for p, e in fixed.items():
                    base[p] = e
                for combo in itertools.product(*fans):
                    for p, e in zip(fan_pos, combo):
                        base[p] = e
                    candidates.append(tuple(base))
                if not is_driver:
                    candidates = [t for t in candidates if t in cells]
            else:
                candidates = [t for t in cells if all(t[p] == e for p, e in fixed.items())]
            for t in candidates:
                if is_driver and not cube.is_leaf_coord(t):
                    continue  # an attribute cube's total element drives no leaf cell (4b.0)
                if self._winning(cube, t) is not rule:
                    continue
                if is_driver:
                    cells.add(t)
                if (cube.name, t) not in self._pending:
                    self._pending.add((cube.name, t))
                    heapq.heappush(self._dirty, (self.rank[key], self.seq, cube.name, t))
                    self.stats["scheduled"] += 1

    def _exists(self, rule: Rule, t: Coord) -> bool:
        return rule_condition(rule.expr, lambda r: self._read(r.cube, self._ref_target(r, t)) is not None) is not False

    def _allocate_key(self, cube: Cube, rule: Rule, t: Coord) -> tuple:
        pool, driver, total = rule.expr.args
        tc = self._ref_target(total, t)
        if not driver_under(driver.cube, self._ref_target(driver, t), total.cube, tc):
            return ("alone", t)  # a group of one: rounded on its own
        return (pool.cube.name, self._ref_target(pool, t), total.cube.name, tc, cube.cell_type(t).scale)

    def _allocated(self, cube: Cube, rule: Rule, t: Coord) -> Dict[Coord, Value]:
        """allocate (docs/allocations.md): the group of t (the rule's tracked cells that exist and
        read the same pool and total cells, at the same scale), rounded together by largest
        remainder to its exact sum rounded half to even, ties to the first cell in coordinate order."""
        key = self._allocate_key(cube, rule, t)
        members = sorted(c for c in self.rule_cells[(cube.name, rule.name)]
                         if c == t or (cube.is_leaf_coord(c) and self._winning(cube, c) is rule and not self._stets(rule, cube, c)
                                       and cube.cell_type(c).kind == "fixed" and self._exists(rule, c) and self._allocate_key(cube, rule, c) == key))
        pool, driver, total = rule.expr.args
        tot = Fraction(self._eval(total, cube, t))
        if tot == 0:
            return {c: None for c in members}
        p, scale = Fraction(self._eval(pool, cube, t)), cube.cell_type(t).scale
        units = {c: p * Fraction(self._eval(driver, cube, c)) / tot * 10 ** scale for c in members}
        floors = {c: math.floor(u) for c, u in units.items()}
        left = round(sum(units.values())) - sum(floors.values())
        for c in sorted(members, key=lambda c: (-(units[c] - floors[c]), c))[:left]:
            floors[c] += 1
        return {c: (None if f == 0 else Decimal(f).scaleb(-scale)) for c, f in floors.items()}

    def _drain(self) -> None:
        while self._dirty:
            _, _, cube_name, t = heapq.heappop(self._dirty)
            self._pending.discard((cube_name, t))
            cube = self.model.cubes[cube_name]
            rule = self._winning(cube, t)
            key = (cube.name, rule.name)  # type: ignore[union-attr]
            # A rule of constants alone (no drivers) covers its target: always fed.
            fed = not self.drivers[key] or any(self._read(d.cube, self._ref_target(d, t)) is not None for d in self.drivers[key])  # type: ignore[arg-type]
            # Fed keeps the cell tracked; it holds a value only where the rule's exact
            # condition holds (a driver alone is not enough: ([X] - 1) * [Y] needs both).
            if self._stets(rule, cube, t):  # type: ignore[arg-type]
                new = self._read(rule.stet_ref.cube, t)  # type: ignore[union-attr]  # the held input (4b.2c)
                if not fed:
                    self.rule_cells[key].discard(t)
            elif fed and self._exists(rule, t) and is_allocate(rule.expr) and cube.cell_type(t).kind == "fixed":  # type: ignore[union-attr]
                group = self._allocated(cube, rule, t)  # type: ignore[arg-type]
                for c, v in group.items():
                    if c != t:
                        self._set_leaf(cube, c, v)
                new = group[t]
            elif fed and rule_condition(rule.expr, lambda r: self._read(r.cube, self._ref_target(r, t)) is not None) is not False:  # type: ignore[union-attr]
                new = coerce(self._eval(rule.expr, cube, t), cube.cell_type(t))  # type: ignore[union-attr]
            elif fed:
                new = None
            else:
                self.rule_cells[key].discard(t)
                new = None
            self.stats["recomputed"] += 1
            self._set_leaf(cube, t, new)

    # ----- public API -------------------------------------------------------------------
    def write(self, cube_name: str, coord: Coord, value: object) -> None:
        """Write one input cell and bring every stored and materialised value up to date."""
        cube = self.model.cube(cube_name)
        number = cube.check_input(coord, value)
        cube = self.model.cubes[self.model.route(cube.name, coord)]  # held under a rule that stets (4b.2c)
        with localcontext(DECIMAL_CONTEXT):
            if number is None:
                self.inputs[cube.name].discard(coord)
            else:
                self.inputs[cube.name].add(coord)
            self._set_leaf(cube, coord, number)
            self._drain()

    @staticmethod
    def _output(value: Value, numeric_type: NumericType) -> Output:
        if value is None:
            return None
        return float(value) if numeric_type.kind == "float" else value

    def value(self, cube_name: str, coord: Coord) -> Output:
        cube = self.model.cube(cube_name)
        with localcontext(DECIMAL_CONTEXT):
            return self._output(self._read(cube, coord), cube.cell_type(coord))

    def read(self, cube_name: str, names: Mapping[str, str]) -> Output:
        return self.value(cube_name, self.model.cube(cube_name).coord(names))

    def leaf_cells(self, cube_name: str) -> Dict[Coord, Output]:
        cube = self.model.cube(cube_name)
        return {c: self._output(v, cube.cell_type(c)) for c, v in sorted(self.leaf[cube.name].items())}
