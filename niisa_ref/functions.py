# SPDX-License-Identifier: AGPL-3.0-only
"""The rule function registry (stage plan 4b.1): one entry per function says everything about it,
and the parser, the cell analysis (which cells exist), the evaluators, explain and the docs read
the entry; none of them names a function. The Rust engine has the same table (engine/src/
functions.rs; `niisa functions` prints it), and tests/test_functions_4b1.py fails when the two
differ, or when an entry lacks docs or cases.

Operators are entries too (`=`, `<>`, `and`, `^`, and `/` as safe_div): `operator` is how a rule
writes them, and `by_name` says whether a rule may also call them by name ("always", "format 0"
for safe_div, which format 1 writes '/', or "never").

Existence, from a fixed vocabulary (condition_tree reads it):
- "first": the first argument decides (abs, a division's numerator, round, ^);
- "any": any argument can make the result non-empty (min, max, comparisons, or, ifempty);
- "all": every argument must be non-empty (and);
- "branches": any branch after the condition (if); when no branch reads a cell, the condition;
- "none": the arguments do not decide (not, isempty: non-empty exactly where the argument is
  empty), so the call counts as a constant.

Three flags serve Rust's exact fixed-point path; the reference does not need them, but the tables
must match. `keeps_zero`: the result is zero when every argument is zero, so a non-zero result
proves the cell exists. `continuous`: a tiny change in an argument makes a tiny change in the
result (comparisons, round and if do not). `rounds`: the result can need rounding to 50 digits
(division, a negative power). Rust evaluates an expression with both a non-continuous and a
rounding function on the reference's 50-digit values, so `[A] / 3 * 3 = [A]` agrees.

Elements as values (4b.2b): a dimension's name in a rule stands for the cell's element in it, and
"text" for a named element. `takes_elements` functions (isleaf, level, isancestor) take element
arguments and read the hierarchy (`reads_structure`: Rust recalculates them on any structure
change); `=` and `<>` also compare two elements of one dimension. An element value is its id.

Cases are conformance examples run against both engines: an expression over the inputs [A], [B]
and [C] of a small model (tests/test_functions_4b1.py), the inputs, and the expected value
(None: the cell does not exist or is empty).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal
from typing import Callable, Dict, List, Optional, Tuple

ZERO = Decimal(0)
ONE = Decimal(1)
EXISTENCE = ("first", "any", "all", "branches", "none")
BY_NAME = ("always", "format 0", "never")
PREC = 50  # evaluator.DECIMAL_CONTEXT
_ROUNDED = Context(prec=PREC, rounding=ROUND_HALF_EVEN)
MAX_POWER = 1000  # |n| of a ^ n; beyond it the result is empty
ROUND_DIGITS = 18  # round(x, n): n from -18 to 18
COMPARISONS = ("=", "<>", "<", "<=", ">", ">=")

Case = Tuple[str, Dict[str, str], Optional[str]]  # expression, inputs by measure, expected value


@dataclass(frozen=True)
class Function:
    name: str
    low: int  # fewest arguments
    high: Optional[int]  # most arguments (None: any number)
    existence: str
    evaluate: Callable[[List[Decimal]], Decimal]
    summary: str  # one line, for the docs and describe_model
    example: str
    cases: Tuple[Case, ...]
    by_name: str = "always"
    operator: Optional[str] = None
    keeps_zero: bool = True
    continuous: bool = True
    rounds: bool = False
    takes_elements: bool = False
    compares_elements: bool = False
    reads_structure: bool = False
    reads_leaves: bool = False  # reads the stored leaves under a total (avgleaves, countleaves, lastleaf): rules for totals only

    def arity(self) -> str:
        if self.low == self.high:
            return str(self.low)
        return f"at least {self.low}" if self.high is None else f"{self.low} to {self.high}"


def _truth(b: bool) -> Decimal:
    return ONE if b else ZERO


def is_allocate(expr) -> bool:
    """A rule whose whole expression is allocate(...): its parts are rounded together (docs/allocations.md)."""
    return type(expr).__name__ == "Call" and expr.name == "allocate"


def driver_under(dcube, dcell, tcube, tcell) -> bool:
    """allocate (docs/allocations.md): a part joins its pool's group only when its driver cell
    counts in the driver total (the same cube; on each dimension the same element, or a leaf
    under the total's with a non-zero weight). A change to any member's driver then changes the
    total, so every engine recalculates the whole group together. Other parts round on their own."""
    if dcell is None or tcell is None or dcube.name != tcube.name:
        return False
    for dim, d, t in zip(dcube.dims, dcell, tcell):
        if d != t and not (dim.is_leaf(d) and dim.leaves_under(t).get(d, 0) != 0):
            return False
    return True


def _allocate_share(args: List[Decimal]) -> Decimal:
    """One part's exact share; the evaluator rounds a pool's parts together (docs/allocations.md)."""
    return ZERO if args[2] == 0 else args[0] * args[1] / args[2]


def _safe_div(args: List[Decimal]) -> Decimal:
    return ZERO if args[1] == 0 else args[0] / args[1]


def whole(d: Decimal, limit: int) -> Optional[int]:
    """d as an int when it is whole and within ±limit, else None."""
    if abs(d) > limit or d != d.to_integral_value():
        return None
    return int(d)


def _round(args: List[Decimal]) -> Decimal:
    """Half-even to n decimals (a negative n rounds to tens, hundreds, ...), as stored values
    round. A value whose rounded form would pass 50 digits is already coarser than asked and
    stays as it is. A fractional n, or one past ±18, gives empty."""
    x, n = args[0], whole(args[1], ROUND_DIGITS)
    if n is None:
        return ZERO
    if x != 0 and x.adjusted() + 1 + n > PREC:
        return x
    return x.quantize(ONE.scaleb(-n), rounding=ROUND_HALF_EVEN)


def _power(args: List[Decimal]) -> Decimal:
    """a ^ n for a whole n within ±1000: exact, then rounded once to 50 digits (a negative n is
    one division, 1 / a ^ -n). 0 ^ 0 is 1. Empty for 0 to a negative power and for a fractional
    or larger n."""
    a, n = args[0], whole(args[1], MAX_POWER)
    if n is None:
        return ZERO
    if n == 0:
        return ONE
    if a == 0:
        return ZERO if n < 0 else a
    sign, digits, exp = a.as_tuple()
    coef = int("".join(map(str, digits))) ** abs(n)
    exact = Decimal((sign if abs(n) % 2 else 0, tuple(int(c) for c in str(coef)), exp * abs(n)))
    return _ROUNDED.plus(exact) if n > 0 else _ROUNDED.divide(ONE, exact)


def _level(dim, eid: int) -> int:
    """0 for a leaf; a total is one more than its highest child (the element's level)."""
    children = dim.elements[eid].children
    return 1 + max(_level(dim, c) for c, _ in children) if children else 0


def _structure(name: str, low: int, high: int, test, summary: str, example: str,
               cases: Tuple[Case, ...]) -> Function:
    return Function(name, low, high, "none", test, summary, example, cases, keeps_zero=False,
                    continuous=False, takes_elements=True, reads_structure=True)


def _compare(op: str, test: Callable[[Decimal, Decimal], bool], summary: str, example: str,
             cases: Tuple[Case, ...]) -> Function:
    return Function(op, 2, 2, "any", lambda a: _truth(test(a[0], a[1])), summary, example, cases,
                    by_name="never", operator=op, keeps_zero=False, continuous=False, compares_elements=op in ("=", "<>"))


REGISTRY: Dict[str, Function] = {f.name: f for f in [
    Function("safe_div", 2, 2, "first", _safe_div,
             "a divided by b; empty when b is zero or empty, never an error (format 1 writes a / b)",
             "[Margin] / [Revenue]",
             (("[A] / [B]", {"A": "10", "B": "4"}, "2.50"), ("[A] / [B]", {"A": "10"}, None), ("[A] / [B]", {"B": "4"}, None)),
             by_name="format 0", operator="/", rounds=True),
    Function("allocate", 3, 3, "all", _allocate_share,
             "shares a pool out in proportion to driver / driver total, rounding each pool's parts together so they sum to the pool (the whole expression of a rule for leaves)",
             "allocate(Rebates![Total Rebates], [Gross Sales], [Gross Sales, Customer:Total Customers])",
             (("allocate([A], [B], [C])", {"A": "10", "B": "1", "C": "4"}, "2.50"), ("allocate([A], [B], [C])", {"A": "10", "B": "1"}, None)),
             rounds=True),
    Function("min", 2, None, "any", min, "the smallest of its arguments (empty counts as zero)",
             "min([Local Amt] * FX![Rate], 350)",
             (("min([A], [B])", {"A": "3", "B": "5"}, "3.00"), ("min([A], [B], [C])", {"A": "3", "B": "-5", "C": "1"}, "-5.00"),
              ("min([A], [B])", {"A": "3"}, None))),
    Function("max", 2, None, "any", max, "the largest of its arguments (empty counts as zero)",
             "max([Forecast], 0)",
             (("max([A], [B])", {"A": "3", "B": "5"}, "5.00"), ("max([A], [B])", {"A": "-3"}, None),
              ("max([A], [B], [C])", {"C": "2"}, "2.00"))),
    Function("abs", 1, 1, "first", lambda a: abs(a[0]), "the value without its sign",
             "abs([Variance])",
             (("abs([A])", {"A": "-7.5"}, "7.50"), ("abs([A])", {}, None))),
    # ----- 4b.2: conditions -----
    Function("if", 3, 3, "branches", lambda a: a[1] if a[0] != 0 else a[2],
             "b where the condition is true (non-zero), else c; the cell exists where a branch can be non-empty",
             "if([Sales] > 100, [Sales] * 0.05, 0)",
             (("if([A] > 2, [B], [C])", {"A": "3", "B": "5", "C": "7"}, "5.00"),
              ("if([A] > 2, [B], [C])", {"A": "1", "B": "5", "C": "7"}, "7.00"),
              ("if([A] > 2, [B], [C])", {"A": "3"}, None),
              ("if([A] > 2, 1, 0)", {"A": "3"}, "1.00"),
              ("if([A] > 2, 1, 0)", {"B": "3"}, None)),
             continuous=False),
    _compare("=", lambda a, b: a == b, "1 where a equals b, else 0 (empty counts as zero)", "[Actual] = [Budget]",
             (("[A] = [B]", {"A": "2", "B": "2"}, "1.00"), ("[A] = [B]", {"A": "2", "B": "3"}, None), ("[A] = 0", {}, None))),
    _compare("<>", lambda a, b: a != b, "1 where a differs from b, else 0; also written !=", "[Actual] <> [Budget]",
             (("[A] <> [B]", {"A": "2", "B": "3"}, "1.00"), ("[A] != [B]", {"A": "2", "B": "2"}, None))),
    _compare("<", lambda a, b: a < b, "1 where a is less than b, else 0", "[Stock] < [Reorder Level]",
             (("[A] < [B]", {"A": "2", "B": "3"}, "1.00"), ("[A] < [B]", {"A": "3", "B": "3"}, None))),
    _compare("<=", lambda a, b: a <= b, "1 where a is at most b, else 0", "[Spend] <= [Limit]",
             (("[A] <= [B]", {"A": "3", "B": "3"}, "1.00"), ("[A] <= [B]", {"A": "4", "B": "3"}, None))),
    _compare(">", lambda a, b: a > b, "1 where a is greater than b, else 0", "[Sales] > 100",
             (("[A] > [B]", {"A": "4", "B": "3"}, "1.00"), ("[A] > [B]", {"A": "-1"}, None))),
    _compare(">=", lambda a, b: a >= b, "1 where a is at least b, else 0", "[Hours] >= 38",
             (("[A] >= [B]", {"A": "3", "B": "3"}, "1.00"), ("[A] >= [B]", {"B": "1"}, None))),
    Function("and", 2, 2, "all", lambda a: _truth(a[0] != 0 and a[1] != 0), "1 where both sides are true (non-zero), else 0",
             "[Sales] > 0 and [Margin] < 0",
             (("[A] > 1 and [B] > 1", {"A": "2", "B": "2"}, "1.00"), ("[A] > 1 and [B] > 1", {"A": "2", "B": "1"}, None)),
             by_name="never", operator="and", continuous=False),
    Function("or", 2, 2, "any", lambda a: _truth(a[0] != 0 or a[1] != 0), "1 where either side is true (non-zero), else 0",
             "[Sales] > 0 or [Orders] > 0",
             (("[A] > 1 or [B] > 1", {"A": "2", "B": "1"}, "1.00"), ("[A] > 1 or [B] > 1", {"A": "1"}, None)),
             by_name="never", operator="or", continuous=False),
    Function("not", 1, 1, "none", lambda a: _truth(a[0] == 0), "1 where its argument is false (zero or empty), else 0",
             "not [Closed]",
             (("not [A] > 1", {"A": "1"}, "1.00"), ("not [A]", {"A": "5"}, None), ("not [A]", {}, "1.00")),
             by_name="never", operator="not", keeps_zero=False, continuous=False),
    Function("isempty", 1, 1, "none", lambda a: _truth(a[0] == 0), "1 where its argument is empty (or zero), else 0",
             "if(isempty([Override]), [Calculated], [Override])",
             (("isempty([A])", {}, "1.00"), ("isempty([A])", {"A": "4"}, None)),
             keeps_zero=False, continuous=False),
    Function("ifempty", 2, 2, "any", lambda a: a[0] if a[0] != 0 else a[1], "a where it is non-empty, else b",
             "ifempty([Override], [Calculated])",
             (("ifempty([A], [B])", {"A": "4", "B": "9"}, "4.00"), ("ifempty([A], [B])", {"B": "9"}, "9.00"), ("ifempty([A], [B])", {}, None)),
             continuous=False),
    Function("round", 2, 2, "first", _round, "a rounded half-even to n decimals (n from -18 to 18; -2 rounds to hundreds)",
             "round([Price] * 1.1, 2)",
             (("round([A] / 3, 1)", {"A": "10"}, "3.30"), ("round([A], -2)", {"A": "1250"}, "1200.00"), ("round([A], 0)", {}, None)),
             continuous=False),
    Function("^", 2, 2, "first", _power, "a to the power n, for a whole n from -1000 to 1000; 0 ^ 0 is 1",
             "[Opening] * (1 + [Rate]) ^ [Years]",
             (("[A] ^ 2", {"A": "1.5"}, "2.25"), ("(1 + [A]) ^ [B]", {"A": "0.1", "B": "-1"}, "0.91"), ("[A] ^ 0.5", {"A": "4"}, None),
              ("[A] ^ 2", {}, None)),
             by_name="never", operator="^", keeps_zero=False, rounds=True),
 # ----- 4b.2b: the hierarchy -----
    _structure("isleaf", 1, 1, lambda a, dim: _truth(dim.is_leaf(int(a[0]))), "1 where the element is a leaf, else 0",
               "if(isleaf(Month), [Amount], [Amount] / 12)",
               (("if(isleaf(Case), [A], [B])", {"A": "4"}, "4.00"), ("isleaf(Case) * [A]", {}, None))),
    _structure("level", 1, 1, lambda a, dim: Decimal(_level(dim, int(a[0]))),
               "the element's level: 0 for a leaf, a total one more than its highest child", "level(Account) = 2",
               (("level(Case) + [A]", {"A": "1"}, "1.00"), ("level(Case) * [A]", {}, None))),
    _structure("isancestor", 1, 2,
               lambda a, dim: _truth(int(a[1]) != int(a[0]) and int(a[1]) in dim.descendants(int(a[0]))),
               "1 where the element (by default the cell's own) is anywhere under the total, in any hierarchy, else 0",
               'if(isancestor("Sales Division"), [Bonus Rate], 0)',
               (('if(isancestor("All Cases"), [A], [B])', {"A": "4", "B": "9"}, "4.00"),
                ('isancestor("All Cases", "K0") * [A]', {}, None))),
    # ----- 4b.3: dates (day numbers, dates.py) -----
    Function("days", 2, 2, "all", lambda a: a[1] - a[0], "the days from the first date to the second (end minus start)",
             'days(attr(Employee, "Start Date"), attr(Month, "End"))',
             (("days([A], [B])", {"A": "45658", "B": "45688"}, "30.00"), ("days([A], [B])", {"A": "45658"}, None))),
    Function("overlap", 4, 4, "all", lambda a: max(min(a[1], a[3]) - max(a[0], a[2]) + 1, ZERO),
             "the days two date ranges share, both ends included: start, end, then the other range's start and end",
             'overlap(attr(Employee, "Start Date"), attr(Employee, "End Date"), attr(Month, "Start"), attr(Month, "End"))',
             (("overlap([A], [B], [A], [C])", {"A": "45658", "B": "45688", "C": "45667"}, "10.00"),
              ("overlap([A], [B], [C], [C])", {"A": "45658", "B": "45660", "C": "45670"}, None),
              ("overlap([A], [B], [C], [C])", {"A": "45658", "B": "45660"}, None)),
             keeps_zero=False),
    # ----- leaves under a total (rules for totals only; rules.py Leaves) -----
    Function("avgleaves", 1, 1, "none", lambda a: ZERO,
             "the average of the stored leaf values under the cell: their total divided by how many hold a value (empty leaves do not count)",
             "rule AvgRate for totals: [Avg Rate] = avgleaves([Avg Rate])",
             (), keeps_zero=False, continuous=False, rounds=True, reads_leaves=True),
    Function("countleaves", 1, 1, "none", lambda a: ZERO, "how many stored leaf cells under the cell hold a value",
             "rule Months for totals: [Months] = countleaves([Sales])",
             (), keeps_zero=False, continuous=False, reads_leaves=True),
    Function("lastleaf", 2, 2, "none", lambda a: ZERO,
             "the value at the last leaf (in outline order) under the cell's element of a dimension, the rest of the cell as it is",
             "rule Closing for totals: [Closing Rate] = lastleaf([Closing Rate], Month)",
             (), keeps_zero=False, continuous=False, reads_leaves=True),
]}


# Functions that evaluate only the arguments they need (the branch taken), given a way to
# evaluate an argument: nested ifs cost one branch each, not all of them. Same results as
# `evaluate` on every argument; Rust's engine.rs does the same.
LAZY: Dict[str, Callable] = {
    "if": lambda ev, a: ev(a[1]) if ev(a[0]) != 0 else ev(a[2]),
    "ifempty": lambda ev, a: (lambda x: x if x != 0 else ev(a[1]))(ev(a[0])),
}


def agent_table() -> List[dict]:
    """The functions and operators a rule can use, as list_functions answers (8b)."""
    return [{"name": f.name, "write": f.operator or f"{f.name}(...)", "arguments": f.arity(), "summary": f.summary,
             "example": f.example,
             **({"format_0_only": True} if f.by_name == "format 0" else {})}
            for f in REGISTRY.values() if f.operator or f.by_name != "never"]


def callable_names(fmt: int) -> Dict[str, Tuple[int, Optional[int]]]:
    """The functions a rule can call by name in this document format, with their argument counts."""
    return {n: (f.low, f.high) for n, f in REGISTRY.items()
            if f.by_name == "always" or (f.by_name == "format 0" and fmt == 0)}


def table() -> List[dict]:
    """The registry without code or cases, as `niisa functions` prints the Rust one."""
    return [{"name": f.name, "low": f.low, "high": f.high, "existence": f.existence, "summary": f.summary,
             "example": f.example, "by_name": f.by_name, "operator": f.operator,
             "keeps_zero": f.keeps_zero, "continuous": f.continuous, "rounds": f.rounds,
             "takes_elements": f.takes_elements, "compares_elements": f.compares_elements, "reads_structure": f.reads_structure,
             "reads_leaves": f.reads_leaves}
            for f in REGISTRY.values()]
