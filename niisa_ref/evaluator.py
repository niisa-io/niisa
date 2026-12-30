# SPDX-License-Identifier: AGPL-3.0-only
"""Naive reference evaluator.

This is the slow, obviously correct version of the engine. It recomputes from scratch, holds
everything in Python dictionaries and favours clarity over speed. Its jobs are to be the
correctness oracle for the fast engine (differential testing), and the backend for the Stage 1
interface-first agent evaluation. It is meant for models up to roughly a million cells.

Semantics:
- Zero and empty are the same. Arithmetic treats empty as 0, and a result of 0 is empty.
- A cell's value comes from the first rule whose target matches it. Otherwise a leaf cell reads
  its input, and a consolidated cell is the weighted sum of its leaf descendants.
- A leaf cell a rule calculates exists only where the rule's condition holds (see
  condition_tree): its same-cube references drive it, else its references to other cubes; a
  rule of constants alone covers its target. Elsewhere it is empty, whatever the expression
  gives there, so leaves and totals agree.
- Float-typed cells never consolidate; their totals exist only if an all_levels rule defines them.
- Text cells hold input only (str values): they never consolidate, and rules neither read nor
  calculate them (the rule compiler refuses that), so they stay out of every numeric path.
- Fixed-point results are rounded half-even to the cell type's scale when a rule result or a
  total is produced, so totals are exact and independent of summation order.
"""

from __future__ import annotations

import itertools
import math
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from fractions import Fraction
from functools import wraps
from typing import Dict, Iterator, List, Mapping, Optional, Set, Tuple, Union

from .errors import RuleError
from .model import Coord, Cube, Model, NumericType, wadd, weight_text, wmul
from .functions import LAZY, REGISTRY, driver_under, is_allocate
from .rules import (BinOp, Call, DateOf, Elem, Leaves, Lookup, Neg, Num, Parent, Ref, Rule, Stet, TextIs, condition_tree, date_value, element_named,  # noqa: F401
                    holds, stets, text_matches, tree_drivers)

DECIMAL_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)
ZERO = Decimal(0)
Value = Optional[Decimal]
Output = Union[Decimal, float, str, None]


def rule_condition(node, nonempty) -> Optional[bool]:
    """Does a leaf rule cell exist (condition_tree), given nonempty(ref) for each reference that
    counts; None when the expression has no condition (constants only: every target cell)."""
    found = condition_tree(node)
    return None if found is None else holds(found[1], nonempty)


def rule_input_cube(model: Model, cube: Cube) -> str:
    from .model import input_cube_name
    return input_cube_name(cube.name)


def numeric_cells(inputs) -> Set[Coord]:
    """The input cells that hold numbers (text cells take no part in totals or rules)."""
    return {k for k, v in inputs.items() if not isinstance(v, str)}


def _exact(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        with localcontext(DECIMAL_CONTEXT):
            return func(*args, **kwargs)

    return wrapper


ALLOCATE_NOTE = ("allocate rounds the parts of one pool together by largest remainder, so they sum to the pool: a part can be one unit above or below its own rounding.")


def coerce(raw: Value, numeric_type: NumericType) -> Value:
    if raw is None or raw == 0:
        return None
    if isinstance(raw, Fraction):  # a total under fractional weights: exact, rounded half-even here
        if numeric_type.kind != "fixed":
            return None
        units = round(raw * 10 ** numeric_type.scale)  # round() on a Fraction is exact, half to even
        return None if units == 0 else Decimal(units).scaleb(-numeric_type.scale)
    if numeric_type.kind == "fixed":
        rounded = raw.quantize(Decimal(1).scaleb(-numeric_type.scale), rounding=ROUND_HALF_EVEN)
        return None if rounded == 0 else rounded
    return raw


class _CubeState:
    def __init__(self, cube: Cube, inputs: Dict[Coord, Decimal]) -> None:
        self.cube = cube
        self.inputs = inputs
        self.populated: Set[Coord] = numeric_cells(inputs)
        self.memo: Dict[Coord, Value] = {}
        self.active: Set[Coord] = set()
        # allocate (docs/allocations.md): per rule, its cells by group (pool cell, total cell, scale).
        self.groups: Dict[str, Dict[tuple, List[Coord]]] = {}


class Evaluator:
    def __init__(self, model: Model, data: Mapping[str, Dict[Coord, Decimal]]) -> None:
        self.model = model
        data = model.initial_data(data)
        self.states: Dict[str, _CubeState] = {
            cube.name: _CubeState(cube, dict(data.get(cube.name, {}))) for cube in model.cubes.values()
        }
        # A cube's rule cells can drive rules in other cubes (4b.0), so population runs over
        # every cube until no cube gains a cell.
        while True:
            before = sum(len(s.populated) for s in self.states.values())
            for state in self.states.values():
                self._populate(state)
            if sum(len(s.populated) for s in self.states.values()) == before:
                break

    # ----- population: which leaf cells rules make non-empty --------------------
    def _populate(self, state: _CubeState) -> None:
        """Find every leaf cell a rule can make non-empty.

        Each rule's condition (condition_tree) is reduced to driver references such that any
        non-empty result needs at least one of them to be non-empty: a product needs every
        factor, so its cheapest is enough; a sum needs any term, so all are used. Each populated
        cell a driver can read maps back to target cells (_driver_spec). Rules run in dependency
        order, so a chain sees the cells of the rules it reads. A rule of constants alone covers
        every leaf of its target. The populated set may be wider than the cells that exist:
        _get applies the exact condition.
        """
        cube = state.cube
        for rule in self._dependency_order(cube):
            found = condition_tree(rule.expr)
            new: Set[Coord] = set()
            if found is None:
                if rule.level == "totals_only":
                    continue  # calculates no leaf cells
                fans = [self._target_leaves(cube, rule, p) for p in range(len(cube.dims))]
                new.update(itertools.product(*fans))
            else:
                drivers = tree_drivers(found[1], lambda lists: min(lists, key=lambda refs: self._driver_cost(state, rule, refs)))
                if rule.stet_ref is not None:
                    drivers = drivers + [rule.stet_ref]  # a held input makes the cell (4b.2c)
                for ref in drivers:
                    new.update(self._driven(cube, rule, ref))
            state.populated |= new

    @staticmethod
    def _target_leaves(cube: Cube, rule: Rule, pos: int) -> List[int]:
        dim = cube.dims[pos]
        allowed = rule.target_sets.get(pos)
        return sorted(e for e in (allowed if allowed is not None else dim.leaf_ids) if dim.is_leaf(e))

    def _driven(self, cube: Cube, rule: Rule, ref: Ref) -> Set[Coord]:
        """The target cells the populated cells a driver can read map back to."""
        source, match, mapping, fan = self._driver_spec(cube, rule, ref)
        positions = [p for p, _ in fan]
        choices = [c for _, c in fan]
        out: Set[Coord] = set()
        cells = self.states[source.name].populated
        if ref.reads_text:  # a text read (4b.3a): text cells drive too
            cells = cells | {k for k, v in self.states[source.name].inputs.items() if isinstance(v, str)}
        for cell in cells:
            if not all(cell[p] in allowed for p, allowed in match.items()):
                continue
            base = [0] * len(cube.dims)
            for mine, theirs in mapping:
                base[mine] = cell[theirs]
            for combo in itertools.product(*choices):
                for p, e in zip(positions, combo):
                    base[p] = e
                out.add(tuple(base))
        return out

    @staticmethod
    def _dependency_order(cube: Cube) -> List[Rule]:
        from .rules import rule_dependencies

        deps = rule_dependencies(cube, cube.rules)
        by_name = {r.name: r for r in cube.rules}
        order: List[Rule] = []
        seen: Set[str] = set()

        def visit(name: str) -> None:
            if name in seen:
                return
            seen.add(name)
            for dep in deps[name]:
                visit(dep)
            order.append(by_name[name])

        for rule in cube.rules:
            visit(rule.name)
        return order

    @classmethod
    def _driver_spec(cls, cube: Cube, rule: Rule, ref: Ref):
        """What a driver reads and where its cells lead: (cube it reads, match: per position of
        that cube the elements a cell must have, mapping: (target position, its position) for
        elements carried over, fan: (target position, target leaves) for the rest).

        Same cube: a dimension the reference names reads the leaves under that element and fans
        out over the target; the others carry over. Another cube: the dimensions it shares with
        this cube (and does not name) carry over, its named ones read the leaves under them, and
        every other dimension of this cube fans out over the target (stage plan 4b.0)."""
        match: Dict[int, frozenset] = {}
        mapping: List[Tuple[int, int]] = []
        fan: List[Tuple[int, List[int]]] = []
        if ref.same_cube:
            for pos in range(len(cube.dims)):
                if pos in ref.lookups:
                    fan.append((pos, cls._target_leaves(cube, rule, pos)))  # read at any element (4b.3a)
                elif pos in ref.overrides:
                    match[pos] = cube.dims[pos].leaf_set_under(ref.overrides[pos])
                    fan.append((pos, cls._target_leaves(cube, rule, pos)))
                else:
                    if pos in rule.target_sets:
                        match[pos] = rule.target_sets[pos]
                    mapping.append((pos, pos))
            return cube, match, mapping, fan
        other = ref.cube
        for pos, e in ref.overrides.items():
            match[pos] = other.dims[pos].leaf_set_under(e)  # type: ignore[union-attr]
        carried = {mine: theirs for theirs, mine in ref.shared if theirs not in ref.overrides}
        for pos in range(len(cube.dims)):
            if pos in carried:
                theirs = carried[pos]
                match[theirs] = frozenset(cls._target_leaves(cube, rule, pos))
                mapping.append((pos, theirs))
            else:
                fan.append((pos, cls._target_leaves(cube, rule, pos)))
        return other, match, mapping, fan

    def _driver_cost(self, state: _CubeState, rule: Rule, refs: List[Ref]) -> int:
        cost = 0
        for ref in refs:
            source, match, _, fan = self._driver_spec(state.cube, rule, ref)
            fan_size = 1
            for _, choices in fan:
                fan_size *= len(choices)
            matches = sum(1 for cell in self.states[source.name].populated if all(cell[p] in a for p, a in match.items()))
            cost += max(matches, 1) * fan_size
        return cost

    # ----- evaluation -----------------------------------------------------------
    def _state(self, cube_name: str) -> _CubeState:
        return self.states[self.model.cube(cube_name).name]

    def _rule_for(self, cube: Cube, coord: Coord) -> Optional[Rule]:
        leaf = cube.is_leaf_coord(coord)
        for rule in cube.rules:
            if rule.matches(coord, leaf):
                return rule
        return None

    def _ref_target(self, ref: Ref, coord: Coord) -> Tuple[_CubeState, Optional[Coord]]:
        """The cell a reference reads from the rule cell coord; None where a lookup names no
        element (4b.3a), so the read is empty."""
        if ref.same_cube:
            cell = list(coord)
        else:
            cell = [0] * len(ref.cube.dims)  # type: ignore[union-attr]
            for ref_pos, my_pos in ref.shared:
                cell[ref_pos] = coord[my_pos]
        for pos, eid in ref.overrides.items():
            cell[pos] = eid
        state = self.states[ref.cube.name]  # type: ignore[union-attr]
        for pos, node in ref.lookups.items():
            eid = self._lookup(node, ref.cube.dims[pos], coord)  # type: ignore[union-attr]
            if eid is None:
                return state, None
            cell[pos] = eid
        return state, tuple(cell)

    def _cell_names(self, ref: Ref, coord: Coord) -> Dict[str, str]:
        """A read whose lookup names no element (4b.3a): the names it has, and for the lookup
        what it read, as '(no element: "EURO")' or '(no element: empty)'."""
        other = ref.cube
        cell = list(self._ref_target(Ref(ref.cube_name, [], cube=other, overrides=dict(ref.overrides), shared=ref.shared), coord)[1])  # type: ignore[arg-type]
        names = other.names(tuple(cell))  # type: ignore[union-attr]
        for pos, node in ref.lookups.items():
            raw = None if isinstance(node, Parent) else self._get(*self._ref_target(node, coord))
            if isinstance(node, Parent):
                shown = "no parent"
            elif raw is None:
                shown = "no element: empty"
            else:
                shown = f'no element: "{raw}"' if isinstance(raw, str) else f"no element: {raw}"
            names[other.dims[pos].name] = f"({shown})" if self._lookup(node, other.dims[pos], coord) is None else other.dims[pos].elements[self._lookup(node, other.dims[pos], coord)].name  # type: ignore[union-attr, index]
        return names

    def _lookup(self, node, dim, coord: Coord) -> Optional[int]:
        """The element of dim a lookup names at the rule cell (4b.3a)."""
        if isinstance(node, Parent):
            return node.of.get(coord[node.pos])  # type: ignore[index]
        return element_named(dim, self._get(*self._ref_target(node, coord)))

    def _get(self, state: _CubeState, coord: Optional[Coord]) -> Value:
        if coord is None:
            return None
        if coord in state.memo:
            return state.memo[coord]
        if coord in state.active:
            raise RuleError(
                f"Evaluating cell {state.cube.names(coord)} of cube '{state.cube.name}' leads back to itself.",
                suggestion="Check the rules that target this cell for a circular reference.",
            )
        state.active.add(coord)
        try:
            cube = state.cube
            rule = self._rule_for(cube, coord)
            if rule is not None and self._stets(rule, state, coord):
                rule = None  # stet: the cell is an input, or a total that consolidates (4b.2c)
                if cube.is_leaf_coord(coord):
                    held = self.states[rule_input_cube(self.model, cube)]
                    value = held.inputs.get(coord)
                else:
                    value = self._consolidate(state, coord)
            elif rule is not None and cube.is_leaf_coord(coord) and not self._exists(rule, state, coord):
                value = None
            elif rule is not None and is_allocate(rule.expr) and cube.cell_type(coord).kind == "fixed":
                value = self._allocated(rule, state, coord)
            elif rule is not None:
                value = coerce(self._eval(rule.expr, state, coord), cube.cell_type(coord))
            elif cube.is_leaf_coord(coord):
                value = state.inputs.get(coord)
            else:
                value = self._consolidate(state, coord)
        finally:
            state.active.discard(coord)
        state.memo[coord] = value
        return value

    def _allocate_key(self, rule: Rule, state: _CubeState, coord: Coord) -> tuple:
        pool, driver, total = rule.expr.args
        (ps, pc), (ds, dc), (ts, tc) = self._ref_target(pool, coord), self._ref_target(driver, coord), self._ref_target(total, coord)
        if not driver_under(ds.cube, dc, ts.cube, tc):
            return ("alone", coord)  # a group of one: rounded on its own
        return (ps.cube.name, pc, ts.cube.name, tc, state.cube.cell_type(coord).scale)

    def _allocated(self, rule: Rule, state: _CubeState, coord: Coord) -> Value:
        """allocate (docs/allocations.md), by its definition: the rule's cells with the same pool
        cell, driver total cell and scale are one group; each gets pool x driver / total exactly,
        and the group is rounded by largest remainder (as spreads are) to its exact sum rounded
        half to even, ties going to the first cell in coordinate order. Every member is kept."""
        cube = state.cube
        groups = state.groups.get(rule.name)
        if groups is None:
            groups = {}
            for c in sorted(state.populated):
                if cube.is_leaf_coord(c) and self._rule_for(cube, c) is rule and not self._stets(rule, state, c) \
                        and cube.cell_type(c).kind == "fixed" and self._exists(rule, state, c):
                    groups.setdefault(self._allocate_key(rule, state, c), []).append(c)
            state.groups[rule.name] = groups
        key = self._allocate_key(rule, state, coord)
        members = groups.get(key, [coord])
        scale = state.cube.cell_type(coord).scale
        pool, driver, total = rule.expr.args
        exact = lambda d: Fraction(d)  # noqa: E731 (a Decimal is an exact fraction)
        t = exact(self._eval(total, state, coord))
        values: Dict[Coord, Value] = {c: None for c in members}
        if t != 0:
            p = exact(self._eval(pool, state, coord))
            units = {c: p * exact(self._eval(driver, state, c)) / t * 10 ** scale for c in members}
            floors = {c: math.floor(u) for c, u in units.items()}
            left = round(sum(units.values())) - sum(floors.values())
            for c in sorted(members, key=lambda c: (-(units[c] - floors[c]), c))[:left]:
                floors[c] += 1
            values = {c: (None if f == 0 else Decimal(f).scaleb(-scale)) for c, f in floors.items()}
        for c, v in values.items():
            if c != coord:
                state.memo[c] = v
        return values[coord]

    def _stets(self, rule: Rule, state: _CubeState, coord: Coord) -> bool:
        return rule.stet_ref is not None and stets(rule.expr, lambda n: self._eval(n, state, coord))

    def stets_at(self, cube_name: str, coord: Coord) -> Optional[Rule]:
        """The rule that stets at the cell (4b.2c), or None."""
        state = self._state(cube_name)
        rule = self._rule_for(state.cube, coord)
        with localcontext(DECIMAL_CONTEXT):
            return rule if rule is not None and self._stets(rule, state, coord) else None

    def _exists(self, rule: Rule, state: _CubeState, coord: Coord) -> bool:
        """Does the leaf rule cell exist (rule_condition); a rule of constants alone covers its target."""
        found = rule_condition(rule.expr, lambda ref: self._get(*self._ref_target(ref, coord)) is not None)
        return True if found is None else found

    def _eval(self, node, state: _CubeState, coord: Coord) -> Decimal:
        if isinstance(node, Num):
            return node.value
        if isinstance(node, Ref):
            other, cell = self._ref_target(node, coord)
            return self._get(other, cell) or ZERO
        if isinstance(node, BinOp):
            left, right = self._eval(node.left, state, coord), self._eval(node.right, state, coord)
            if node.op == "+":
                return left + right
            if node.op == "-":
                return left - right
            return left * right
        if isinstance(node, Neg):
            return -self._eval(node.operand, state, coord)
        if isinstance(node, Elem):
            return Decimal(coord[node.pos] if node.eid is None else node.eid)
        if isinstance(node, Parent):
            return Decimal(node.of.get(coord[node.pos], -1))  # type: ignore[index]
        if isinstance(node, Lookup):
            eid = self._lookup(node.node, state.cube.dims[node.pos], coord)
            return Decimal(-1 if eid is None else eid)
        if isinstance(node, TextIs):
            return Decimal(text_matches(self._get(*self._ref_target(node.ref, coord)), node))
        if isinstance(node, DateOf):
            return date_value(self._get(*self._ref_target(node.ref, coord)))
        if isinstance(node, Leaves):
            return self._leaves(node, coord)
        if isinstance(node, Stet):
            raise AssertionError("stet is reached only where the rule stets, which _get checks first")
        if isinstance(node, Call):
            if node.name in LAZY:
                return LAZY[node.name](lambda n: self._eval(n, state, coord), node.args)
            f = REGISTRY[node.name]
            args = [self._eval(a, state, coord) for a in node.args]
            if f.takes_elements:
                # an element that is not there (a root's parent, a text naming none): not a leaf,
                # no level, under nothing (4b.3a)
                return ZERO if any(a < 0 for a in args) else f.evaluate(args, state.cube.dims[node.args[0].pos])
            return f.evaluate(args)
        raise TypeError(f"Unknown node {node!r}")

    def _leaves(self, node, coord: Coord) -> Decimal:
        """avgleaves, countleaves, lastleaf (incremental.py _leaves): the leaves under the cell the
        reference points at, summed exactly (weights as the hierarchy gives them)."""
        state, target = self._ref_target(node.ref, coord)
        if target is None:
            return ZERO
        cube = state.cube
        if node.fn == "last":
            dim, e = cube.dims[node.pos], target[node.pos]
            while dim.elements[e].children:
                e = dim.elements[e].children[-1][0]
            target = tuple(e if p == node.pos else x for p, x in enumerate(target))
        weights = [dim.leaves_under(e) for dim, e in zip(cube.dims, target)]
        total, count = ZERO, 0
        for leaf in state.populated:
            factor = 1
            for pos, w in enumerate(weights):
                x = w.get(leaf[pos])
                if not x:
                    break
                factor *= x
            else:
                value = self._get(state, leaf)
                if value and not isinstance(value, str):
                    total, count = wadd(total, wmul(value, factor)), count + 1
        if node.fn == "count":
            return Decimal(count)
        if node.fn == "last":
            return total
        return total / count if count else ZERO

    def _consolidate(self, state: _CubeState, coord: Coord) -> Value:
        cube = state.cube
        numeric_type = cube.cell_type(coord)
        if numeric_type.kind in ("float", "text"):
            return None
        weights = [dim.leaves_under(e) for dim, e in zip(cube.dims, coord)]
        size = 1
        for w in weights:
            size *= len(w)
        if size == 0:
            return None
        total = ZERO
        if size <= len(state.populated):
            for combo in itertools.product(*(list(w.items()) for w in weights)):
                leaf = tuple(e for e, _ in combo)
                if leaf not in state.populated:
                    continue
                value = self._get(state, leaf)
                if value:
                    factor = 1
                    for _, w in combo:
                        factor *= w
                    total = wadd(total, wmul(value, factor))
        else:
            for leaf in state.populated:
                factor = 1
                for pos, w in enumerate(weights):
                    x = w.get(leaf[pos])
                    if x is None:
                        break
                    factor *= x
                else:
                    value = self._get(state, leaf)
                    if value:
                        total = wadd(total, wmul(value, factor))
        return coerce(total, numeric_type)

    # ----- public API -----------------------------------------------------------
    @staticmethod
    def _output(value: Value, numeric_type: NumericType) -> Output:
        if value is None:
            return None
        return float(value) if numeric_type.kind == "float" else value

    @_exact
    def value(self, cube_name: str, coord: Coord) -> Output:
        state = self._state(cube_name)
        return self._output(self._get(state, coord), state.cube.cell_type(coord))

    def read(self, cube_name: str, names: Mapping[str, str]) -> Output:
        """Read one cell by element names, for example {'Entity': 'Group', 'Account': 'EBITDA', ...}."""
        return self.value(cube_name, self.model.cube(cube_name).coord(names))

    def write(self, cube_name: str, coord: Coord, value: object) -> None:
        """Write one input cell, then recompute everything from scratch.

        Slow by design: there is no cache to invalidate, so this is the answer key that the
        incremental engine is tested against.
        """
        cube = self.model.cube(cube_name)
        number = cube.check_input(coord, value)
        state = self.states[self.model.route(cube.name, coord)]
        if number is None:
            state.inputs.pop(coord, None)
        else:
            state.inputs[coord] = number
        for each in self.states.values():
            each.populated = numeric_cells(each.inputs)
            each.memo.clear()
            each.groups.clear()
        for each in self.states.values():
            self._populate(each)

    @_exact
    def leaf_cells(self, cube_name: str) -> Iterator[Tuple[Coord, Output]]:
        """Every non-empty leaf cell, inputs (text too) and rule results, in coordinate order."""
        state = self._state(cube_name)
        rows = []
        for coord in sorted(state.populated | set(state.inputs)):
            value = self._get(state, coord)
            if value is not None:
                rows.append((coord, self._output(value, state.cube.cell_type(coord))))
        return iter(rows)

    @_exact
    def explain(self, cube_name: str, names: Mapping[str, str], hidden=None) -> dict:
        """Why a cell has its value: the input, the rule and its inputs, or the consolidation.
        hidden(coord), when given, says a leaf the caller may not read: it is counted among the
        contributors, never named or valued (security step 3)."""
        state = self._state(cube_name)
        cube = state.cube
        coord = cube.coord(names)
        numeric_type = cube.cell_type(coord)
        result = {
            "cube": cube.name,
            "cell": cube.names(coord),
            "value": self._output(self._get(state, coord), numeric_type),
            "type": str(numeric_type),
        }
        rule = self._rule_for(cube, coord)
        stet = rule if rule is not None and self._stets(rule, state, coord) else None
        if stet is not None:
            rule = None
            result.update(stet_rule=stet.name, note=f"Rule '{stet.name}' stets here, so the cell is an input.")
        if rule is not None:
            inputs = []
            for ref in rule.refs:
                if ref is rule.stet_ref:
                    continue
                other, cell = self._ref_target(ref, coord)
                inputs.append({
                    "cube": other.cube.of if ref.held else other.cube.name,
                    "cell": self._cell_names(ref, coord) if cell is None else other.cube.names(cell),
                    "value": self._output(self._get(other, cell), other.cube.cell_type(cell)),
                    **({"input": True} if ref.held else {}),
                })
            label = ", ".join(cube.dims[p].display_name(coord[p]) for p in sorted(rule.target_sets))
            values = [i["value"] for i in inputs]
            formula = f"{label} = {_render(rule.expr, rule.refs, values, cube)} = {_shown(result['value'])}"
            result.update(source="rule", rule=rule.name, rule_text=rule.text,
                          **({"rule_description": rule.description} if getattr(rule, "description", None) else {}),
                          formula=formula, inputs=inputs)
            if is_allocate(rule.expr) and cube.is_leaf_coord(coord) and numeric_type.kind == "fixed":
                own = coerce(self._eval(rule.expr, state, coord), numeric_type)
                result["allocation"] = {"own_rounding": self._output(own, numeric_type), "note": ALLOCATE_NOTE}
        elif cube.is_leaf_coord(coord):
            held = state.inputs if stet is None else self.states[rule_input_cube(self.model, cube)].inputs
            result.update(source="input" if coord in held else "empty")
        elif numeric_type.kind == "float":
            result.update(source="empty", note="Float cells do not consolidate; define totals with an all_levels rule.")
        elif numeric_type.kind == "text":
            result.update(source="empty", note="Text cells do not consolidate; read the leaf cells to see their text.")
        else:
            weights = [dim.leaves_under(e) for dim, e in zip(cube.dims, coord)]
            contributors, unread = [], 0
            for leaf in state.populated:
                factor = 1
                for pos, w in enumerate(weights):
                    x = w.get(leaf[pos])
                    if x is None:
                        break
                    factor *= x
                else:
                    value = self._get(state, leaf)
                    if value and hidden is not None and hidden(leaf):
                        unread += 1
                    elif value:
                        contributors.append((abs(value), leaf, value, factor))
            contributors.sort(key=lambda c: (-c[0], c[1]))  # ties in coordinate order, not set order
            result.update(
                source="consolidation",
                contributing_leaf_cells=len(contributors) + unread,
                top_contributors=[
                    {"cell": cube.names(leaf), "value": value, "weight": weight_text(factor)}
                    for _, leaf, value, factor in contributors[:5]
                ],
                **({"contributors_you_cannot_read": unread} if unread else {}),
            )
        return result

    # ----- finding rule errors (8a.5b) -----------------------------------------------------
    def rule_break(self, cube: Cube, coord: Coord, rule: Rule) -> Optional[Tuple[str, Optional[Tuple[Cube, Coord]]]]:
        """Why part of a rule cell's expression gives empty: ("division by empty", divisor) for a
        division whose divisor is empty (or zero), or ("empty lookup", cell) for a reference to
        another cube that reads empty. The first in the expression, outer before inner and left
        before right; the cell is None when the divisor is not a single reference. None if neither."""
        state = self._state(cube.name)

        def walk(node):
            if isinstance(node, Call):
                if node.name == "safe_div" and self._eval(node.args[1], state, coord) == 0:
                    d = node.args[1]
                    if isinstance(d, Ref):
                        other, cell = self._ref_target(d, coord)
                        return "division by empty", (other.cube, cell)
                    return "division by empty", None
                args = node.args
                if REGISTRY[node.name].existence == "branches":  # if: the condition and the branch taken
                    args = [args[0], args[1] if self._eval(args[0], state, coord) != 0 else args[2]]
                return next((r for r in map(walk, args) if r), None)
            if isinstance(node, BinOp):
                return walk(node.left) or walk(node.right)
            if isinstance(node, Neg):
                return walk(node.operand)
            if isinstance(node, Ref) and node.lookups:
                found = next((r for r in map(walk, [n for n in node.lookups.values() if isinstance(n, Ref)]) if r), None)
                if found:
                    return found
                other, cell = self._ref_target(node, coord)
                if cell is None:
                    return "lookup names no element", (other.cube, self._cell_names(node, coord))
            if isinstance(node, DateOf):
                found = walk(node.ref)
                if found:
                    return found
                other, cell = self._ref_target(node.ref, coord)
                raw = self._get(other, cell)
                if isinstance(raw, str) and date_value(raw) == 0:
                    return "not a date", (other.cube, cell)
                return None
            if isinstance(node, (Lookup, TextIs)):
                return walk(node.node if isinstance(node, Lookup) else node.ref)
            if isinstance(node, Ref) and not node.same_cube and not node.held:
                other, cell = self._ref_target(node, coord)
                if not self._get(other, cell):
                    return "empty lookup", (other.cube, cell)
            return None

        with localcontext(DECIMAL_CONTEXT):
            return walk(rule.expr)

    def trace(self, cube_name: str, names: Mapping[str, str], limit: int = 50) -> Tuple[List[dict], dict]:
        """explain_cell's trace: from a rule cell, follow the first cell its rule reads that a rule
        calculates, and so on back, until a cell whose rule divides by an empty divisor, reads an
        empty cell of another cube, or reads no calculated cell. Returns the cells followed (each
        with its rule and formula) and where and why it stopped."""
        cube = self.model.cube(cube_name)
        coord = cube.coord(names)
        steps: List[dict] = []
        while True:
            rule = self._rule_for(cube, coord)
            end: dict = {"cube": cube.name, "cell": cube.names(coord)}
            if rule is not None and self.stets_at(cube.name, coord) is not None:
                rule = None
            if rule is None:  # only the traced cell itself
                end["reason"] = self.explain(cube.name, cube.names(coord))["source"]
                return steps, end
            found = self.rule_break(cube, coord, rule)
            if found:
                end["reason"] = found[0]
                if found[1]:
                    cell = found[1][1]
                    end["reads"] = {"cube": found[1][0].name, "cell": cell if isinstance(cell, dict) else found[1][0].names(cell)}
                return steps, end
            # Follow the first calculated cell it reads that is empty, else the first calculated cell.
            following, empty, seen = None, [], set()
            for ref in rule.refs:
                if ref.cube.kind == "input":  # type: ignore[union-attr]
                    continue  # the inputs held under rule cells (4b.2c) are not followed
                other, cell = self._ref_target(ref, coord)
                if cell is None:  # a lookup names no element (4b.3a): an empty read, nothing to follow
                    empty.append({"cube": other.cube.name, "cell": self._cell_names(ref, coord)})
                    continue
                blank = not self._get(other, cell)
                calculated = self._rule_for(other.cube, cell) is not None and self.stets_at(other.cube.name, cell) is None  # stet: an input
                if calculated and (following is None or (blank and not following[2])):
                    following = (other.cube, cell, blank)
                if (other.cube.name, cell) not in seen and blank:
                    empty.append({"cube": other.cube.name, "cell": other.cube.names(cell)})
                seen.add((other.cube.name, cell))
            if following is None:
                end["reason"] = "reads no calculated cell"
                if empty:
                    end["empty_reads"] = empty
                return steps, end
            if len(steps) == limit:
                end.update(reason="step limit", note=f"Stopped after {limit} steps: call explain_cell with trace on this cell to go on.")
                return steps, end
            cube, coord, _ = following
            e = self.explain(cube.name, cube.names(coord))
            steps.append({k: e[k] for k in ("cube", "cell", "value", "rule", "formula")})


# ----- explain_cell's formula: the rule in plain words with its values ------------------------
def _shown(value: object) -> str:
    """A value as the formula shows it: fixed with thousands separators, floats as JSON writes
    them, empty as 'empty'."""
    if value is None:
        return "empty"
    if isinstance(value, float):
        return repr(value)
    text = str(value)
    sign, digits = ("-", text[1:]) if text.startswith("-") else ("", text)
    whole, dot, frac = digits.partition(".")
    if not whole.isdigit() or (dot and not frac.isdigit()):
        return text
    groups = []
    while len(whole) > 3:
        groups.insert(0, whole[-3:])
        whole = whole[:-3]
    return sign + ",".join([whole] + groups) + dot + frac


# Loosest first; unary minus is 7 and a number, reference or call 9. Comparisons do not chain.
_PRECEDENCE = {"or": 1, "and": 2, "=": 4, "<>": 4, "<": 4, "<=": 4, ">": 4, ">=": 4, "+": 5, "-": 5, "*": 6, "/": 6, "^": 8}
_NEG, _NOT, _ATOM = 7, 3, 9


def _render(node: object, refs: List[Ref], values: List[object], cube: Cube) -> str:
    """The expression with each reference shown as [its elements] and value: '[Revenue] 9,800.00
    / [Units] 40.00'. Division (safe_div) is written '/'."""
    def lookup(n: object) -> str:
        if isinstance(n, Parent):
            return n.label()
        return label(n)  # type: ignore[arg-type]

    def label(ref: Ref) -> str:
        other = ref.cube
        if ref.attr_of is not None:
            return f'attr({other.of}, "{other.dims[1].elements[ref.overrides[1]].name}")'  # type: ignore[union-attr]
        items = {p: other.dims[p].display_name(e) for p, e in ref.overrides.items() if len(other.dims[p].elements) > 1}  # type: ignore[union-attr]
        items.update({p: f"{other.dims[p].name}:{lookup(n)}" for p, n in ref.lookups.items()})  # type: ignore[union-attr]
        names = [items[p] for p in sorted(items)]
        if ref.held:
            prefix = "" if ref.held_of is None else f"{other.of}: "
            return f"input([{prefix}{', '.join(names)}])"
        prefix = "" if ref.same_cube else f"{other.name}: " if names else other.name  # Cube![] reads as [Cube]
        return f"[{prefix}{', '.join(names)}]"

    def walk(n: object) -> Tuple[str, int]:
        if isinstance(n, Num):
            return str(n.value), _ATOM
        if isinstance(n, Stet):
            return "stet", _ATOM
        if isinstance(n, Elem):
            return (n.dim_name if n.eid is None else f'"{cube.dims[n.pos].elements[n.eid].name}"'), _ATOM
        if isinstance(n, Ref):
            i = next(k for k, r in enumerate(refs) if r is n)
            return f"{label(n)} {_shown(values[i])}", _ATOM
        if isinstance(n, Parent):
            return n.label(), _ATOM
        if isinstance(n, Lookup):
            return walk(n.node)
        if isinstance(n, TextIs):
            return f'{walk(n.ref)[0]} {"<>" if n.negate else "="} "{n.text}"', 4
        if isinstance(n, DateOf):
            return (f"date({walk(n.ref)[0]})" if n.explicit else walk(n.ref)[0]), _ATOM
        if isinstance(n, Leaves):
            name = {"avg": "avgleaves", "count": "countleaves", "last": "lastleaf"}[n.fn]
            return (f"{name}({walk(n.ref)[0]}, {cube.dims[n.pos].name})" if n.fn == "last" else f"{name}({walk(n.ref)[0]})"), _ATOM
        if isinstance(n, Neg):
            text, prec = walk(n.operand)
            return "-" + (text if prec >= _NEG else f"({text})"), _NEG
        operator = REGISTRY[n.name].operator if isinstance(n, Call) else n.op
        if isinstance(n, Call) and operator == "not":
            text, prec = walk(n.args[0])
            return "not " + (text if prec >= _NOT else f"({text})"), _NOT
        if isinstance(n, BinOp) or operator is not None:
            left, right = (n.left, n.right) if isinstance(n, BinOp) else (n.args[0], n.args[1])
            mine = _PRECEDENCE[operator]
            (lt, lp), (rt, rp) = walk(left), walk(right)
            if operator == "^":  # right to left
                lt = lt if lp > mine else f"({lt})"
                rt = rt if rp >= _NEG else f"({rt})"
            else:
                lt = lt if lp >= mine and not (mine == 4 and lp == 4) else f"({lt})"
                rt = rt if rp > mine or (rp == mine and operator in ("+", "*", "and", "or")) else f"({rt})"
            return f"{lt} {operator} {rt}", mine
        return f"{n.name}({', '.join(walk(a)[0] for a in n.args)})", _ATOM

    return walk(node)[0]
