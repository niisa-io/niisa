# SPDX-License-Identifier: AGPL-3.0-only
"""Rule language: parsing, name resolution and definition-time checks.

    rule <name> for leaves|totals|all: <target> = <expression>                (format 1)
    rule <name> at leaf_only|totals_only|all_levels: <target> = <expression>  (format 0)

Format 1 (the model document's "format": 1) writes levels in words and division as '/', which
gives empty for a zero or empty denominator. Format 0, the syntax before it, writes the same
levels as leaf_only, totals_only and all_levels and division as safe_div(a, b), and refuses '/'.
Both compile to the same rules.

leaf_only rules calculate leaf cells (their results consolidate);
all_levels rules calculate every cell of their target; totals_only rules calculate only cells
with a consolidated element, so the target's leaves keep their inputs.

<target> is a reference such as [Reporting Amt, Account:FX Translated]. An expression combines
numbers, references, + - *, parentheses and functions (safe_div, min, max, abs). A reference
[a, Dim:b] reads the cell at the current coordinate with the named elements substituted. A
reference to another cube is written Cube![...]; dimensions shared with the current cube follow
the current coordinate, and the others must be pinned. Plain '/' is rejected in favour of
safe_div so that an empty or zero denominator cannot fail at read time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, FrozenSet, List, Mapping, Optional, Tuple, Union

from .errors import ModelError, RuleError, closest
from .model import SETTINGS, Coord, Cube, Model, normalise

LEVELS = ("leaf_only", "all_levels", "totals_only")
LEVEL_WORDS = {"leaves": "leaf_only", "totals": "totals_only", "all": "all_levels"}  # format 1
from .functions import COMPARISONS, REGISTRY, callable_names  # noqa: E402 (the function registry, 4b.1)

KEYWORDS = ("and", "or", "not")  # format 1's logical operators (4b.2)


_HEADER = re.compile(r"^\s*rule\s+([A-Za-z_]\w*)\s+at\s+(\w+)\s*:\s*(.*)$", re.S)
_HEADER_1 = re.compile(r"^\s*rule\s+([A-Za-z_]\w*)\s+for\s+(\w+)\s*:\s*(.*)$", re.S)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_IDENT = re.compile(r"[A-Za-z_]\w*")
# A cube reference: one or more words (Monthly Sales, #_Entity), then '!'. Only a cube name can
# start with '#' (the system prefix '#_').
_CUBE_REF = re.compile(r"(#?[A-Za-z_]\w*(?:\s+[A-Za-z_]\w*)*)\s*!(?!=)")  # not !=, a comparison


# ----- syntax tree -------------------------------------------------------------
@dataclass
class Num:
    value: Decimal


@dataclass
class Ref:
    cube_name: Optional[str]
    items: List[Tuple[Optional[str], str, bool]]  # (dimension or None, name, names a subset)
    content: str = ""  # the text between the brackets, which format 1 reads against the cube's names
    # input([X]) (4b.2c): reads the input held under a rule cell that stets. Once resolved, the
    # reference reads the cube's companion (#_input_<Cube>), and held_of is the cube as written.
    held: bool = False
    held_of: Optional[str] = None
    # Lookups (4b.3a): an element position given by a value read per cell, Dim:attr(Entity,
    # "Currency"), Dim:Cube![Text Cell] or Dim:parent(Dim). lookup_nodes are the parsed ones, in
    # the order their placeholders (LOOKUP + index) stand in the items; lookups maps the position
    # in the referenced cube to its node once resolved.
    lookup_nodes: List["Node"] = field(default_factory=list)
    lookups: Dict[int, "Node"] = field(default_factory=dict)
    attr_of: Optional[Tuple[str, str]] = None  # attr(Dim, "Attribute"): (dimension, attribute) as written
    reads_text: bool = False  # read as text (a lookup, or a text comparison), not as a number
    leaves: bool = False  # read by avgleaves, countleaves or lastleaf: only the stored leaves under the cell
    # Filled in by resolution:
    cube: Optional[Cube] = None
    overrides: Dict[int, int] = field(default_factory=dict)  # dim position in ref cube -> element id
    shared: List[Tuple[int, int]] = field(default_factory=list)  # (ref cube pos, rule cube pos)

    @property
    def same_cube(self) -> bool:
        return self.cube_name is None

    def __setstate__(self, state: dict) -> None:
        # Saved states from before lookups (4b.3a) have none of their fields.
        state.setdefault("lookup_nodes", [])
        state.setdefault("lookups", {})
        state.setdefault("attr_of", None)
        state.setdefault("reads_text", False)
        state.setdefault("leaves", False)
        self.__dict__.update(state)


@dataclass
class BinOp:
    op: str
    left: "Node"
    right: "Node"


@dataclass
class Neg:
    operand: "Node"


@dataclass
class Call:
    name: str
    args: List["Node"]


@dataclass
class Text:
    """A quoted name, "CC1": resolved to an element when the rule compiles."""
    value: str


@dataclass
class Stet:
    """stet (4b.2c): in a branch of if or ifempty, the rule does not calculate the cell; it holds
    an input, kept in the cube's companion #_input_<Cube>. A total that stets consolidates."""


@dataclass
class Elem:
    """An element as a value (4b.2b): the cell's own element in a dimension (a dimension's name in
    the rule), or a named one (a quoted name, once resolved). Filled in by _typed."""
    dim_name: str
    pos: Optional[int] = None  # the dimension's position in the rule's cube
    eid: Optional[int] = None  # a named element; None: the cell's own


@dataclass
class Parent:
    """parent(Dim) inside a reference (4b.3a): the parent of the cell's element in the
    dimension's first hierarchy; a root has none, and the reference reads empty."""
    dim_name: str
    pos: Optional[int] = None  # the dimension's position in the rule's cube
    of: Dict[int, int] = field(default_factory=dict)  # element id -> parent id
    # prev(Dim, n) and next(Dim, n) (4b.4) are maps too: the element n before or after at the
    # same level, in definition order across the whole dimension.
    fn: str = "parent"
    offset: int = 1

    def label(self) -> str:
        return f"{self.fn}({self.dim_name})" if self.fn == "parent" or self.offset == 1 else f"{self.fn}({self.dim_name}, {self.offset})"

    def fill(self, dim) -> None:
        """The map over dim's elements (model.py Element.parents[0]; functions._level)."""
        if self.fn == "parent":
            self.of = {e.id: e.parents[0][0] for e in dim.elements if e.parents}
            return
        from .functions import _level
        by_level: Dict[int, List[int]] = {}
        for e in dim.elements:
            by_level.setdefault(_level(dim, e.id), []).append(e.id)
        step = -self.offset if self.fn == "prev" else self.offset
        self.of = {}
        for ids in by_level.values():
            for k, eid in enumerate(ids):
                if 0 <= k + step < len(ids):
                    self.of[eid] = ids[k + step]


@dataclass
class Lookup:
    """A text read as an element of a dimension of the rule's cube (4b.3a), so it compares with
    elements: attr(Employee, "Default CC") = Cost Centre. Its value is the element's id, or -1
    (no element) where the text is blank or names none."""
    node: "Node"
    pos: int


@dataclass
class TextIs:
    """A text read compared with a quoted text (4b.3a): attr(Account, "Type") = "Revenue". 1 where
    the text equals it (case and spacing as names compare), else 0; negated for <>."""
    ref: "Ref"
    text: str
    negate: bool = False  # <>: 1 where the text differs (an empty text differs from any name)


@dataclass
class DateOf:
    """A text read as a date's day number (4b.3, dates.py): a date attribute read by attr(), or
    date(<text read>). Empty where the text is empty or not a date."""
    ref: "Ref"
    explicit: bool = False  # written date(...)


@dataclass
class Leaves:
    """avgleaves([X]), countleaves([X]) or lastleaf([X], Dim): reads the stored leaves of this
    cube under the cell (functions.py reads_leaves). Rules for totals only. pos: Dim's position
    (lastleaf)."""
    fn: str  # "avg", "count" or "last"
    ref: "Ref"
    pos: Optional[int] = None


LEAF_FUNCTIONS = {"avgleaves": "avg", "countleaves": "count", "lastleaf": "last"}


def _allocate_calls(node) -> int:
    """How many allocate calls the expression holds, at any depth."""
    here = int(isinstance(node, Call) and node.name == "allocate")
    children = [node.left, node.right] if isinstance(node, BinOp) else [node.operand] if isinstance(node, Neg) \
        else node.args if isinstance(node, Call) else []
    return here + sum(_allocate_calls(c) for c in children)


def _check_allocate(name: str, level: str, expr) -> None:
    """allocate (docs/allocations.md): the whole expression of a rule for leaves, its pool and
    driver total each one cell's reference, so the rule's cells group by those two cells."""
    n = _allocate_calls(expr)
    if n == 0:
        return
    shape = f"rule {name} for leaves: <target> = allocate(<pool>, <driver>, <driver total>)"
    if n > 1 or not (isinstance(expr, Call) and expr.name == "allocate"):
        raise RuleError(f"Rule '{name}' uses allocate inside a larger expression; allocate is the whole expression, so a pool's parts can be "
                        "rounded together.", suggestion=f"Write it as: {shape}. Scale the pool or the driver inside the arguments.")
    if level != "leaf_only":
        raise RuleError(f"Rule '{name}' allocates, so it goes in a rule for leaves: the parts are stored and rounded together.",
                        suggestion=f"Write it as: {shape}.")
    if not all(isinstance(a, Ref) for a in expr.args):
        raise RuleError(f"In rule '{name}', allocate's pool, driver and driver total are each a reference to one cell, such as "
                        "Rebates![Total Rebates]: the parts that read the same two cells are rounded together.",
                        suggestion=f"Write it as: {shape}.")


def _has_leaves(node) -> bool:
    if isinstance(node, Leaves):
        return True
    for child in ([node.left, node.right] if isinstance(node, BinOp) else [node.operand] if isinstance(node, Neg)
                  else node.args if isinstance(node, Call) else []):
        if _has_leaves(child):
            return True
    return False


@dataclass
class DateCall:
    """date(<expression>) as parsed, before _typed makes it a DateOf."""
    arg: "Node"


Node = Union[Num, Ref, BinOp, Neg, Call, Text, Elem, Stet, Parent, Lookup, TextIs, DateOf, DateCall]
LOOKUP = "\x00"  # stands in a reference's items for a lookup: LOOKUP + its index in lookup_nodes


def text_matches(raw, test: "TextIs") -> int:
    """1 where a text read equals the quoted text as names compare (4b.3a), else 0; <> negates.
    An empty read equals nothing."""
    from .model import normalise
    same = isinstance(raw, str) and normalise(raw) == normalise(test.text)
    return int(same != test.negate)


def date_value(raw) -> Decimal:
    """A text read as a date's day number (4b.3); zero (empty) where it is not a date."""
    from . import dates
    day = dates.serial(raw) if isinstance(raw, str) else None
    return Decimal(0) if day is None else Decimal(day)


def element_named(dim, raw) -> Optional[int]:
    """The element a looked-up value names (4b.3a): text by name or alias, a whole number by
    its digits (2025 and 2025.00 name "2025"); None for empty, a fraction, or no such element."""
    if raw is None:
        return None
    if isinstance(raw, str):
        name = raw
    else:
        value = Decimal(raw)
        if value != value.to_integral_value():
            return None
        name = str(int(value))
    return dim.resolve(name).id if dim.has(name) else None



@dataclass
class Rule:
    name: str
    level: str
    text: str
    target: Ref
    expr: Node
    refs: List[Ref]
    target_sets: Dict[int, FrozenSet[int]]
    description: Optional[str] = None
    # A rule with stet: its own cell in the companion cube, where the inputs under it are held.
    stet_ref: Optional[Ref] = None

    def matches(self, coord: Coord, is_leaf: bool) -> bool:
        if self.level == "leaf_only" and not is_leaf or self.level == "totals_only" and is_leaf:
            return False
        return all(coord[pos] in allowed for pos, allowed in self.target_sets.items())


# ----- parsing -----------------------------------------------------------------
def _tokenize(body: str, rule_name: str, fmt: int = 0) -> List[Tuple[str, object]]:
    tokens: List[Tuple[str, object]] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            end = body.find('"', i + 1)
            if end < 0:
                raise RuleError(f"Rule '{rule_name}' has a '\"' with no closing '\"'.", suggestion='Close every name in quotes: "CC1".')
            tokens.append(("TEXT", body[i + 1:end]))
            i = end + 1
            continue
        if ch == "[":
            end = _close(body, i, fmt)
            if end < 0:
                raise RuleError(f"Rule '{rule_name}' has a '[' with no closing ']'.",
                                suggestion="Close every reference with ']'.")
            tokens.append(("REF", (None, body[i + 1:end])))
            i = end + 1
            continue
        number = _NUMBER.match(body, i)
        if number:
            tokens.append(("NUM", Decimal(number.group())))
            i = number.end()
            continue
        ident = _IDENT.match(body, i)
        if ident or (ch == "#" and _CUBE_REF.match(body, i)):
            cube = _CUBE_REF.match(body, i)
            words = cube.group(1).split() if cube else []
            if len(words) > 1 and words[0].lower() in KEYWORDS:
                tokens.append(("IDENT", words[0]))  # `and FX![Rate]`: the keyword, then the cube
                i += len(words[0])
                continue
            if cube:
                name = " ".join(words)
                after = body[cube.end():].lstrip()
                if not after.startswith("["):
                    raise RuleError(f"In rule '{rule_name}', '{name}!' must be followed by a reference in brackets.",
                                    suggestion=f"Write {name}![Element, Dim:Element].")
                start = body.index("[", cube.end())
                end = _close(body, start, fmt)
                if end < 0:
                    raise RuleError(f"Rule '{rule_name}' has a '[' with no closing ']'.")
                tokens.append(("REF", (name, body[start + 1:end])))
                i = end + 1
            else:
                assert ident is not None
                tokens.append(("IDENT", ident.group()))
                i = ident.end()
            continue
        two = body[i:i + 2]
        if two in ("<=", ">=", "<>", "!="):
            tokens.append(("OP", two))
            i += 2
            continue
        if ch in "+-*/(),=<>^":
            tokens.append(("OP", ch))
            i += 1
            continue
        ops = (["+", "-", "*", "/"] if fmt else ["+", "-", "*"]) + ["^", *COMPARISONS, "!="]
        raise RuleError(f"Rule '{rule_name}' contains an unexpected character '{ch}'.",
                        ["numbers", "[references]", "Cube![references]"] + ops + ["(", ")", ","] + list(callable_names(fmt)),
                        "Element names with special characters go inside square brackets.")
    return tokens


class _Parser:
    def __init__(self, tokens: List[Tuple[str, object]], rule_name: str, fmt: int = 0) -> None:
        self.tokens = tokens
        self.pos = 0
        self.rule_name = rule_name
        self.fmt = fmt

    def ref(self, cube_name: Optional[str], content: str) -> "Ref":
        """A reference, its lookups parsed and replaced by placeholders (4b.3a)."""
        content, nodes = _split_lookups(content, self.rule_name, self.fmt)
        return Ref(cube_name, _parse_items(content, self.rule_name, self.fmt), content, lookup_nodes=nodes)

    def dimension_words(self, what: str) -> str:
        words = []
        while self.peek() is not None and self.peek()[0] == "IDENT":  # type: ignore[index]
            words.append(str(self.take()[1]))
        if not words:
            raise RuleError(f"In rule '{self.rule_name}', {what} takes a dimension's name first.",
                            suggestion='Write attr(Entity, "Currency") or parent(Region).')
        return " ".join(words)

    def attr_or_parent(self, name: str) -> "Node":
        """attr(Dim, "Attribute"): the attribute of the cell's element, a read of the cell
        #_Dim![#_Dim_:Attribute]; parent(Dim): the parent of the cell's element (4b.3a)."""
        self.expect_op("(")
        dim = self.dimension_words(name)
        if name == "parent":
            self.expect_op(")")
            return Parent(dim)
        if name in ("prev", "next"):
            offset = 1
            if self.peek() == ("OP", ","):
                self.take()
                token = self.take()
                if token[0] != "NUM" or token[1] != int(token[1]) or int(token[1]) < 1:  # type: ignore[call-overload]
                    raise RuleError(f"In rule '{self.rule_name}', {name} takes a whole number of steps of at least 1.",
                                    suggestion=f"Write {name}({dim}) or {name}({dim}, 3).")
                offset = int(token[1])  # type: ignore[call-overload]
            self.expect_op(")")
            return Parent(dim, fn=name, offset=offset)
        self.expect_op(",")
        token = self.take()
        if token[0] != "TEXT":
            raise RuleError(f"In rule '{self.rule_name}', attr takes the attribute's name in quotes.",
                            suggestion=f'Write attr({dim}, "Currency").')
        self.expect_op(")")
        attribute = str(token[1])
        return Ref(None, [], "", attr_of=(dim, attribute))

    def date(self) -> "Node":
        """date("13 Nov 2025") is that day's number; date(<text read>) reads one per cell (4b.3)."""
        from . import dates
        self.expect_op("(")
        token = self.peek()
        if token is not None and token[0] == "TEXT" and self.tokens[self.pos + 1:self.pos + 2] == [("OP", ")")]:
            self.take()
            self.expect_op(")")
            text = str(token[1])
            if dates.ambiguous(text):
                raise RuleError(f"In rule '{self.rule_name}', date(\"{text}\") is ambiguous: day and month order differ by country.",
                                suggestion=dates.SUGGESTION)
            day = dates.serial(text)
            if day is None:
                raise RuleError(f"In rule '{self.rule_name}', \"{text}\" is not a date.", suggestion=dates.SUGGESTION)
            return Num(Decimal(day))
        arg = self.expr()
        self.expect_op(")")
        return DateCall(arg)

    def peek(self) -> Optional[Tuple[str, object]]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> Tuple[str, object]:
        token = self.peek()
        if token is None:
            raise RuleError(f"Rule '{self.rule_name}' ends unexpectedly.", suggestion="Check for a missing operand or ')'.")
        self.pos += 1
        return token

    def expect_op(self, op: str) -> None:
        token = self.take()
        if token != ("OP", op):
            raise RuleError(f"Rule '{self.rule_name}' expected '{op}' but found '{token[1]}'.")

    def expr(self) -> Node:
        """Loosest first: or, and, not, a comparison (one, not chained), + -, * /, unary minus, ^."""
        node = self.conjunction()
        while self._keyword("or"):
            node = Call("or", [node, self.conjunction()])
        return node

    def _keyword(self, word: str) -> bool:
        token = self.peek()
        if token is not None and token[0] == "IDENT" and str(token[1]).lower() == word:
            self.take()
            return True
        return False

    def conjunction(self) -> Node:
        node = self.negation()
        while self._keyword("and"):
            node = Call("and", [node, self.negation()])
        return node

    def negation(self) -> Node:
        if self._keyword("not"):
            return Call("not", [self.negation()])
        node = self.sum()
        token = self.peek()
        if token is not None and token[0] == "OP" and token[1] in COMPARISONS + ("!=",):
            self.take()
            op = "<>" if token[1] == "!=" else str(token[1])
            node = Call(op, [node, self.sum()])
            after = self.peek()
            if after is not None and after[0] == "OP" and after[1] in COMPARISONS + ("!=",):
                raise RuleError(f"Rule '{self.rule_name}' chains comparisons ('{op}' then '{after[1]}').",
                                suggestion="Join two comparisons with and: [A] < [B] and [B] < [C].")
        return node

    def sum(self) -> Node:
        node = self.term()
        while self.peek() in (("OP", "+"), ("OP", "-")):
            op = self.take()[1]
            node = BinOp(str(op), node, self.term())
        return node

    def term(self) -> Node:
        node = self.unary()
        while self.peek() in (("OP", "*"), ("OP", "/")):
            op = self.take()[1]
            if op == "/" and self.fmt:
                node = Call("safe_div", [node, self.unary()])
                continue
            if op == "/":
                raise RuleError(
                    f"Rule '{self.rule_name}' uses plain division '/'.",
                    ["safe_div(numerator, denominator)"],
                    "Use safe_div, which returns empty when the denominator is zero or empty instead of failing at read time.",
                )
            node = BinOp("*", node, self.unary())
        return node

    def unary(self) -> Node:
        """Unary minus binds looser than ^: -2 ^ 2 is -4, as in mathematics."""
        if self.peek() == ("OP", "-"):
            self.take()
            return Neg(self.unary())
        return self.power()

    def power(self) -> Node:
        node = self.factor()
        if self.peek() == ("OP", "^"):
            self.take()
            return Call("^", [node, self.unary()])  # right to left: 2 ^ 3 ^ 2 is 2 ^ 9
        return node

    def factor(self) -> Node:
        kind, value = self.take()
        if kind == "NUM":
            return Num(value)  # type: ignore[arg-type]
        if kind == "TEXT":
            return Text(str(value))
        if kind == "REF":
            cube_name, content = value  # type: ignore[misc]
            return self.ref(cube_name, content)
        if kind == "OP" and value == "(":
            node = self.expr()
            self.expect_op(")")
            return node
        if kind == "IDENT" and str(value).lower() in KEYWORDS:
            raise RuleError(f"Rule '{self.rule_name}' has '{value}' where a number, reference or function was expected.",
                            suggestion="and, or and not join conditions: [A] > 0 and not [B] > 0.")
        if kind == "IDENT" and str(value).lower() == "stet" and self.peek() != ("OP", "("):
            return Stet()
        if kind == "IDENT" and str(value).lower() in ("attr", "parent", "prev", "next") and self.peek() == ("OP", "("):
            return self.attr_or_parent(str(value).lower())
        if kind == "IDENT" and str(value).lower() == "date" and self.peek() == ("OP", "("):
            return self.date()
        if kind == "IDENT" and str(value).lower() == "input" and self.peek() == ("OP", "("):
            self.take()
            token = self.peek()
            if token is None or token[0] != "REF":
                raise RuleError(f"In rule '{self.rule_name}', input takes a reference, such as input([Sales]).",
                                suggestion="input([X]) reads the input held under a rule cell that stets.")
            cube_name, content = self.take()[1]  # type: ignore[misc]
            self.expect_op(")")
            return Ref(cube_name, _parse_items(content, self.rule_name, self.fmt), content, held=True, held_of=cube_name)
        if kind == "IDENT" and self.peek() != ("OP", "("):
            # A dimension's name: the cell's element in it (Cost Centre = "CC1").
            words = [str(value)]
            while self.peek() is not None and self.peek()[0] == "IDENT" and str(self.peek()[1]).lower() not in KEYWORDS:  # type: ignore[index]
                words.append(str(self.take()[1]))
            return Elem(" ".join(words))
        if kind == "IDENT":
            name = str(value).lower()
            functions = callable_names(self.fmt)
            if name == "safe_div" and self.fmt:
                raise RuleError(f"Rule '{self.rule_name}' calls safe_div, which format 1 writes as '/'.", ["numerator / denominator"],
                                "Write a / b: it gives empty when b is zero or empty.")
            if name not in functions:
                raise RuleError(f"Rule '{self.rule_name}' calls unknown function '{value}'.", list(functions),
                                "Element names go inside square brackets, for example [Revenue].")
            self.expect_op("(")
            args = [self.expr()]
            while self.peek() == ("OP", ","):
                self.take()
                args.append(self.expr())
            self.expect_op(")")
            low, high = functions[name]
            if len(args) < low or (high is not None and len(args) > high):
                expected = str(low) if low == high else f"at least {low}" if high is None else f"{low} to {high}"
                raise RuleError(f"In rule '{self.rule_name}', {name} takes {expected} arguments but got {len(args)}.")
            return Call(name, args)
        raise RuleError(f"Rule '{self.rule_name}' has '{value}' where a number, reference or function was expected.")


Item = Tuple[Optional[str], str, bool]  # (dimension or None, name, names a subset)

_LOOKUP_START = re.compile(r"\s*(?:(?i:attr|parent|prev|next)\s*\(|\[|#?[A-Za-z_]\w*(?:\s+[A-Za-z_]\w*)*\s*!\s*\[)")


def _lookup_end(content: str, start: int) -> int:
    """The index after the lookup starting at start: through the bracket or parenthesis that
    closes its first one, skipping quoted text."""
    depth = 0
    i = start
    while i < len(content):
        ch = content[i]
        if ch == '"':
            end = content.find('"', i + 1)
            i = len(content) if end < 0 else end + 1
            continue
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return -1


def _split_lookups(content: str, rule_name: str, fmt: int) -> Tuple[str, List["Node"]]:
    """Lookups in a reference's items (4b.3a): after a dimension's colon, attr(...), parent(...),
    a reference [..] or Cube![..] is parsed as an expression and replaced by a placeholder."""
    nodes: List[Node] = []
    out = []
    i = 0
    while i < len(content):
        ch = content[i]
        out.append(ch)
        i += 1
        if ch != ":":
            continue
        m = _LOOKUP_START.match(content, i)
        if not m:
            continue
        end = _lookup_end(content, i)
        if end < 0:
            raise RuleError(f"In rule '{rule_name}', the lookup '{content[i:].strip()}' is not closed.",
                            suggestion="Close it with ')' or ']'.")
        text = content[i:end]
        parser = _Parser(_tokenize(text, rule_name, fmt), rule_name, fmt)
        node = parser.expr()
        if parser.peek() is not None:
            raise RuleError(f"In rule '{rule_name}', the lookup '{text.strip()}' has unexpected text '{parser.peek()[1]}'.")  # type: ignore[index]
        if not isinstance(node, (Ref, Parent)):
            raise RuleError(f"In rule '{rule_name}', the lookup '{text.strip()}' must be attr(...), parent(...) or a reference.",
                            suggestion='Write Currency:attr(Entity, "Currency"), Region:parent(Region) or Currency:Settings![Entity Currency].')
        out.append(f"{LOOKUP}{len(nodes)}")
        nodes.append(node)
        i = end
    return "".join(out), nodes


def _parse_items(content: str, rule_name: str, fmt: int = 0) -> List[Item]:
    """A reference's items, split at commas and at the first colon. Format 1 groups them later,
    against the referenced cube's names (_group_items), so names may hold ',' and ':'; here it
    only checks that no item is empty."""
    items: List[Item] = []
    if not content.strip():
        return items  # Cube![]: every dimension follows the cell or is pinned by the cube (4b.5)
    for raw in content.split(","):
        text = raw.strip()
        if not text:
            raise RuleError(f"Rule '{rule_name}' has an empty item in reference [{content}].")
        if ":" in text:
            dim, name = text.split(":", 1)
            items.append((dim.strip(), name.strip(), False))
        else:
            items.append((None, text, False))
    return items


def _subset_item(dim: Optional[str], name: str) -> Item:
    if name.startswith("{") and name.endswith("}"):
        return dim, name[1:-1].strip(), True
    return dim, name, False


def _readings(cube: Cube, text: str) -> List[Item]:
    """The ways format 1 can read an item's text: qualified at each colon whose left side is a
    dimension of the cube, then the whole text as a name."""
    from .model import normalise
    dims = {normalise(d.name) for d in cube.dims}
    out = [_subset_item(text[:i].strip(), text[i + 1:].strip()) for i, ch in enumerate(text)
           if ch == ":" and normalise(text[:i]) in dims]
    return out + [_subset_item(None, text)]


def _names(cube: Cube, item: Item) -> bool:
    """Does the item name something in the cube (an element, or a subset)?"""
    from .model import normalise
    dim_name, name, is_subset = item
    dims = [d for d in cube.dims if dim_name is None or normalise(d.name) == normalise(dim_name)]
    if is_subset:
        return any(normalise(n) == normalise(name) for d in dims for n in d.subsets)
    return any(d.has(name) for d in dims)


LIST = "\x01"  # an element list in a target, {a, b, c}, as an item's name: LIST + the text inside the braces


def _lists_out(content: str, cube: Optional[Cube] = None) -> Tuple[str, List[str]]:
    """Braces holding a comma, Product:{P1, P2}, are an element list (4b.4, the user): each is
    replaced by a placeholder so the items split as before. Braces with one name, or naming a
    subset of the cube's dimensions ({Odd, Even}), stay a subset."""
    from .model import normalise
    subsets = {normalise(n) for d in (cube.dims if cube is not None else []) for n in d.subsets}
    out, lists, i = [], [], 0
    while i < len(content):
        if content[i] == "{":
            end = content.find("}", i)
            if end > 0 and "," in content[i + 1:end] and normalise(content[i + 1:end]) not in subsets:
                out.append(f"{{{LIST}{len(lists)}}}")
                lists.append(content[i + 1:end])
                i = end + 1
                continue
        out.append(content[i])
        i += 1
    return "".join(out), lists


def _group_items(cube: Cube, content: str) -> List[Item]:
    """Format 1: a reference's items read against the cube's names, so a name is written exactly
    as it is, commas and colons included. From each comma, the longest run of comma-separated
    text that names something is one item; text that names nothing is read as format 0 reads it
    (split at its first colon), so the error is the usual one. An element list {a, b} is one item."""
    content, lists = _lists_out(content, cube)
    items = _group_plain(cube, content)
    return [(d, LIST + lists[int(n[len(LIST):])] if n.startswith(LIST) else n, sub) for d, n, sub in items]


def _group_plain(cube: Cube, content: str) -> List[Item]:
    if not content.strip():
        return []  # Cube![] (4b.5)
    parts = content.split(",")
    items: List[Item] = []
    k = 0
    while k < len(parts):
        for j in range(len(parts), k, -1):
            text = ",".join(parts[k:j]).strip()
            hit = next((r for r in _readings(cube, text) if _names(cube, r)), None)
            if hit is not None:
                items.append(hit)
                k = j
                break
        else:
            text = parts[k].strip()
            dim, name = (text.split(":", 1) if ":" in text else (None, text))
            items.append(_subset_item(dim.strip() if dim is not None else None, name.strip()))
            k += 1
    return items


def _close(body: str, start: int, fmt: int) -> int:
    """The index of the ']' closing the '[' at start, or -1. Format 1 lets a name hold balanced
    brackets ([Mix [a], Local Amt])."""
    if not fmt:
        return body.find("]", start)
    depth = 0
    for i in range(start, len(body)):
        if body[i] == "[":
            depth += 1
        elif body[i] == "]":
            depth -= 1
            if depth == 0:
                return i
    return -1


def parse_rule(text: str, fmt: int = 0) -> Tuple[str, str, Ref, Node]:
    if fmt:
        return _parse_rule_1(text)
    header = _HEADER.match(text)
    if not header:
        raise RuleError(
            f"Could not read rule: '{text.strip()[:80]}'.",
            ["rule <name> at leaf_only: [Target] = <expression>", "rule <name> at all_levels: [Target] = <expression>",
             "rule <name> at totals_only: [Target] = <expression>"],
            "Start with 'rule', give a name, an evaluation level and a colon.",
        )
    name, level, body = header.group(1), header.group(2), header.group(3)
    if level not in LEVELS:
        raise RuleError(f"Rule '{name}' has unknown evaluation level '{level}'.", LEVELS,
                        "Use leaf_only for base-level rules whose results consolidate, all_levels for ratios at every level, and totals_only for rules on totals only (their leaves keep their inputs).")
    return name, level, *_parse_body(body, name, 0)  # type: ignore[return-value]


def _parse_rule_1(text: str) -> Tuple[str, str, Ref, Node]:
    header = _HEADER_1.match(text)
    if not header:
        old = _HEADER.match(text)
        if old:
            word = {v: k for k, v in LEVEL_WORDS.items()}.get(old.group(2), "leaves")
            raise RuleError(f"Rule '{old.group(1)}' is written in format 0 ('at {old.group(2)}').", [f"rule {old.group(1)} for {w}:" for w in LEVEL_WORDS],
                            f"Format 1 names the level in words: rule {old.group(1)} for {word}: ...")
        t = text.strip()
        prefix = {"n": "leaves", "c": "totals"}.get(t[:1].lower()) if t[1:2] == ":" else None
        if prefix:
            raise RuleError(f"Could not read rule: '{t[:80]}'. A {t[0].upper()}: prefix is written as the level 'for {prefix}', with a name.",
                            [f"rule <name> for {prefix}: {t[2:].strip()[:60]}"],
                            "Start with 'rule', give a name, then 'for leaves' (N:), 'for totals' (C:) or 'for all' (no prefix), and a colon.")
        raise RuleError(
            f"Could not read rule: '{t[:80]}'.",
            [f"rule <name> for {w}: [Target] = <expression>" for w in LEVEL_WORDS],
            "Start with 'rule', give a name, 'for' and a level, and a colon.",
        )
    name, word, body = header.group(1), header.group(2), header.group(3)
    if word.lower() not in LEVEL_WORDS:
        raise RuleError(f"Rule '{name}' has unknown level '{word}'.", list(LEVEL_WORDS),
                        "Use leaves for rules on leaf cells, whose results consolidate; all for ratios at every level; "
                        "and totals for rules on totals only (their leaves keep their inputs).")
    return name, LEVEL_WORDS[word.lower()], *_parse_body(body, name, 1)  # type: ignore[return-value]


def _parse_body(body: str, name: str, fmt: int) -> Tuple[Ref, Node]:
    parser = _Parser(_tokenize(body, name, fmt), name, fmt)
    kind, value = parser.take()
    if kind != "REF" or value[0] is not None:  # type: ignore[index]
        raise RuleError(f"Rule '{name}' must start with a target reference in this cube, such as [Reporting Amt].")
    if _split_lookups(value[1], name, fmt)[1]:  # type: ignore[index]
        raise RuleError(f"In rule '{name}', the target has a lookup; a lookup must follow a dimension's name in a reference it reads.",
                        suggestion="A rule's target names its elements; lookups go in the references on the right.")
    target = Ref(None, _parse_items(value[1], name, fmt), value[1])  # type: ignore[index]
    parser.expect_op("=")
    expr = parser.expr()
    if parser.peek() is not None:
        raise RuleError(f"Rule '{name}' has unexpected text after the expression: '{parser.peek()[1]}'.")  # type: ignore[index]
    return target, expr


# ----- resolution and checks ---------------------------------------------------
def _walk_refs(node: Node) -> List[Ref]:
    """The references the expression reads, a reference's lookups after it (4b.3a)."""
    if isinstance(node, Ref):
        return [node] + [r for n in node.lookup_nodes for r in _walk_refs(n)]
    if isinstance(node, Lookup):
        return _walk_refs(node.node)
    if isinstance(node, (TextIs, DateOf)):
        return _walk_refs(node.ref)
    if isinstance(node, DateCall):
        return _walk_refs(node.arg)
    if isinstance(node, BinOp):
        return _walk_refs(node.left) + _walk_refs(node.right)
    if isinstance(node, Neg):
        return _walk_refs(node.operand)
    if isinstance(node, Call):
        return [r for arg in node.args for r in _walk_refs(arg)]
    return []


def _resolve_subset(cube: Cube, dim_name: Optional[str], sname: str, rule_name: str) -> Tuple[int, List[int]]:
    """A subset in a rule's target: its dimension's position and its members, which must not
    change with data so that the rule's region is fixed when the model compiles."""
    from .model import is_system_name, normalise
    from .subsets import changes_with, find_subset, fixed_members
    if dim_name is not None:
        pos = cube.dim_index(dim_name)
    else:
        hits = [p for p, d in enumerate(cube.dims) if any(normalise(n) == normalise(sname) for n in d.subsets)]
        if not hits:
            options = [f"{d.name}:{{{m}}}" for d in cube.dims for m in closest(sname, [n for n in d.subsets if not is_system_name(n)], 3)]
            raise RuleError(f"In rule '{rule_name}', '{{{sname}}}' is not a subset of any dimension of cube '{cube.name}'.",
                            options, "Fix the subset name, or qualify it as Dimension:{Subset}.")
        if len(hits) > 1:
            raise RuleError(f"In rule '{rule_name}', subset '{{{sname}}}' is ambiguous in cube '{cube.name}'.",
                            [f"{cube.dims[p].name}:{{{sname}}}" for p in hits], "Qualify it with its dimension.")
        pos = hits[0]
    dim = cube.dims[pos]
    subset = find_subset(dim, sname, ModelError)
    if subset.scope != "shared":
        raise RuleError(f"In rule '{rule_name}', subset '{subset.name}' of '{dim.name}' is private, so it cannot be a rule's target.",
                        suggestion="Make the subset shared, or target a shared one: a rule changes numbers everyone sees.")
    reason = changes_with(subset)
    if reason is not None:
        raise RuleError(f"In rule '{rule_name}', subset '{subset.name}' of '{dim.name}' changes with {reason}, so it cannot be a rule's target.",
                        suggestion="Target a subset defined by its hierarchy, name patterns or a picklist, whose members do not change with the data.")
    getattr(cube, "_rule_subsets", set()).add((dim.name, subset.name))
    ids = fixed_members(dim, subset)
    if not ids:
        raise RuleError(f"In rule '{rule_name}', subset '{subset.name}' of '{dim.name}' has no elements.",
                        suggestion="Target a subset with at least one element.")
    return pos, ids


def _resolve_list(cube: Cube, dim_name: Optional[str], text: str, rule_name: str) -> Tuple[int, List[int]]:
    """An element list in a target, Dim:{a, b, c}: the dimension's position and the elements, each
    the longest run of comma-separated text naming one (names may hold commas)."""
    if dim_name is None:
        raise RuleError(f"In rule '{rule_name}', the list {{{text}}} needs its dimension, as Product:{{{text}}}.",
                        suggestion="Name the dimension before the braces.")
    pos = cube.dim_index(dim_name)
    dim = cube.dims[pos]
    parts = text.split(",")
    ids: List[int] = []
    k = 0
    while k < len(parts):
        for j in range(len(parts), k, -1):
            name = ",".join(parts[k:j]).strip()
            if dim.has(name):
                ids.append(dim.resolve(name).id)
                k = j
                break
        else:
            dim.resolve(parts[k].strip())  # raises, with the closest names
    return pos, ids


def _resolve_items(cube: Cube, items: List[Item], rule_name: str, fmt: int = 0,
                   target: bool = False) -> Dict[int, Union[int, List[int]]]:
    """Each item's dimension position and element id; in a format 1 target, a subset item gives
    its members instead."""
    result: Dict[int, Union[int, List[int]]] = {}
    for dim_name, name, is_subset in items:
        if name.startswith(LOOKUP):
            if dim_name is None or target:
                raise RuleError(f"In rule '{rule_name}', a lookup must follow a dimension's name in a reference it reads, as Currency:attr(Entity, \"Currency\").",
                                suggestion="A rule's target names its elements; lookups go in the references on the right.")
            try:
                pos = cube.dim_index(dim_name)
            except ModelError as exc:
                raise RuleError(f"In rule '{rule_name}': {exc.problem}", exc.valid_options, exc.suggestion) from None
            if pos in result:
                raise RuleError(f"In rule '{rule_name}', a reference names dimension '{cube.dims[pos].name}' twice.",
                                suggestion="Give each dimension at most once per reference.")
            result[pos] = -1 - int(name[len(LOOKUP):])  # a lookup's index, moved to Ref.lookups by _resolve_ref
            continue
        sname = name if is_subset else None
        if sname is not None and sname.startswith(LIST) and not target:
            raise RuleError(f"In rule '{rule_name}', a reference names a list of elements {{{name[len(LIST):]}}}, but only a rule's target can.",
                            suggestion="Name one element in the reference; the target can cover many.")
        if sname is not None and not target:
            raise RuleError(f"In rule '{rule_name}', a reference names subset '{{{name}}}', but only a rule's target can name a subset.",
                            suggestion="Name one element in the reference; the target can cover many.")
        try:
            if sname is not None and sname.startswith(LIST):
                pos, member_ids = _resolve_list(cube, dim_name, sname[len(LIST):], rule_name)
            elif sname is not None:
                pos, member_ids = _resolve_subset(cube, dim_name, sname, rule_name)
            elif dim_name is not None:
                pos = cube.dim_index(dim_name)
                element = cube.dims[pos].resolve(name)
            else:
                hits = [p for p, d in enumerate(cube.dims) if d.has(name)]
                if not hits:
                    options = [f"{d.name}:{m}" for d in cube.dims for m in closest(name, [e.name for e in d.elements], 3)]
                    raise RuleError(f"In rule '{rule_name}', '{name}' is not an element of any dimension of cube '{cube.name}'.",
                                    options, "Fix the element name, or qualify it as Dimension:Element.")
                if len(hits) > 1:
                    raise RuleError(f"In rule '{rule_name}', '{name}' is ambiguous in cube '{cube.name}'.",
                                    [f"{cube.dims[p].name}:{name}" for p in hits], "Qualify it with its dimension.")
                pos = hits[0]
                element = cube.dims[pos].resolve(name)
        except ModelError as exc:
            raise RuleError(f"In rule '{rule_name}': {exc.problem}", exc.valid_options, exc.suggestion) from None
        if pos in result:
            raise RuleError(f"In rule '{rule_name}', a reference names dimension '{cube.dims[pos].name}' twice.",
                            suggestion="Give each dimension at most once per reference.")
        result[pos] = member_ids if sname is not None else element.id
    return result


def _attr_ref(model: Model, cube: Cube, ref: Ref, rule_name: str) -> None:
    """attr(Dim, "Attribute") reads #_Dim![#_Dim_:Attribute] at the cell's element of Dim (4b.3a)."""
    from .model import attribute_cube_name, attribute_dimension_name, normalise
    dim_text, attribute = ref.attr_of  # type: ignore[misc]
    pos = _dimension(cube, rule_name, dim_text)
    dim = cube.dims[pos]
    if not dim.live_attributes():
        raise RuleError(f"In rule '{rule_name}', attr reads an attribute of '{dim.name}', which declares none.",
                        suggestion=f'Declare it under the dimension\'s "attributes", such as "attributes": {{"{attribute}": {{"kind": "text"}}}}.')
    names = [n for n in dim.live_attributes() if normalise(n) == normalise(attribute)]
    if not names:
        raise RuleError(f"In rule '{rule_name}', '{dim.name}' has no attribute '{attribute}'.",
                        closest(attribute, dim.live_attributes()) or dim.live_attributes(),
                        "Use one of the dimension's attributes.")
    ref.cube_name = attribute_cube_name(dim.name)
    ref.items = [(attribute_dimension_name(dim.name), names[0], False)]
    ref.content = f"{attribute_dimension_name(dim.name)}:{names[0]}"


def _resolve_lookups(model: Model, cube: Cube, ref: Ref, rule_name: str) -> None:
    """Move lookup placeholders from overrides to ref.lookups, each checked against the rule's
    cube: parent() of the same dimension as the position it gives (4b.3a)."""
    for pos, value in list(ref.overrides.items()):
        if not isinstance(value, int) or value >= 0:
            continue
        del ref.overrides[pos]
        node = ref.lookup_nodes[-1 - value]
        dim = ref.cube.dims[pos]  # type: ignore[union-attr]
        if isinstance(node, Parent):
            node.pos = _dimension(cube, rule_name, node.dim_name)
            if cube.dims[node.pos] is not dim:
                raise RuleError(f"In rule '{rule_name}', {node.fn}({cube.dims[node.pos].name}) gives an element of '{cube.dims[node.pos].name}', "
                                f"but the reference reads it as '{dim.name}'.", suggestion=f"Write {dim.name}:{node.fn}({dim.name}).")
            node.dim_name = dim.name
            node.fill(dim)
        else:
            node.reads_text = True  # type: ignore[union-attr]
        ref.lookups[pos] = node


def _resolve_ref(model: Model, cube: Cube, ref: Ref, rule_name: str, target: bool = False) -> None:
    fmt = getattr(model, "format", 0)
    if ref.attr_of is not None:
        _attr_ref(model, cube, ref, rule_name)
    if ref.same_cube:
        ref.cube = cube
        if fmt:
            ref.items = _group_items(cube, ref.content)
        ref.overrides = _resolve_items(cube, ref.items, rule_name, fmt, target)  # type: ignore[assignment]
        _resolve_lookups(model, cube, ref, rule_name)
        return
    try:
        other = model.cube(ref.cube_name or "")
    except ModelError as exc:
        raise RuleError(f"In rule '{rule_name}': {exc.problem}", exc.valid_options, exc.suggestion) from None
    if other.deleted and not cube.deleted:  # 8b: a deleted cube is read by no live rule
        raise RuleError(f"In rule '{rule_name}': There is no cube '{ref.cube_name}'.",
                        [n for n, c in model.cubes.items() if c.kind != "input" and not c.deleted], "Use one of the model's cubes.")
    ref.cube = other
    if fmt:
        ref.items = _group_items(other, ref.content)
    ref.overrides = _resolve_items(other, ref.items, rule_name, fmt)  # type: ignore[assignment]
    _resolve_lookups(model, cube, ref, rule_name)
    ref.shared = []
    for pos, dim in enumerate(other.dims):
        if pos in ref.overrides or pos in ref.lookups:
            continue
        mine = [p for p, d in enumerate(cube.dims) if d is dim]
        if mine:
            ref.shared.append((pos, mine[0]))
        elif len(dim.elements) == 1:
            ref.overrides[pos] = 0
        else:
            raise RuleError(
                f"In rule '{rule_name}', cube '{other.name}' has dimension '{dim.name}', which cube '{cube.name}' does not, so the reference must pin it.",
                [f"{dim.name}:{e.name}" for e in dim.elements[:10]],
                f"Add an item such as {other.name}![..., {dim.name}:{dim.elements[0].name}].",
            )


SAME_CUBE, OTHER_CUBE = 2, 1  # how strongly a kind of reference decides where a rule cell exists


def condition_tree(node):
    """Where a leaf rule cell exists, as a tree over the expression's references: None (no
    condition), a Ref, or ("and" | "or", [trees]), with its strength: (strength, tree).

    A product needs every factor, a sum or difference any term, and a call follows its registry
    entry's existence (functions.py): safe_div, abs, round and ^ their first argument, min, max,
    comparisons and or any, and every argument, if any branch (else its condition), and not and
    isempty none (they count as constants). Negation passes its operand through. At each node only the parts with the strongest kind
    of reference count (stage plan 4b.0): same-cube references, else references to other cubes;
    constants never count. So [X] - 1 and [X] * FX![Rate] exist where [X] is non-empty, as before,
    and a rule reading only other cubes, such as Attr![Default FTE] * Assignment![Flag], exists
    where both are non-empty. A rule of constants alone has no condition: it covers its target."""
    if isinstance(node, (Num, Elem, Stet, Parent, Leaves)):
        return None  # stet: the cell holds an input there, which drives it (the engines add stet_ref); Leaves: rules for totals
    if isinstance(node, (Lookup, TextIs, DateOf)):
        return condition_tree(node.node if isinstance(node, Lookup) else node.ref)
    if isinstance(node, Ref):
        strength = SAME_CUBE if node.same_cube else OTHER_CUBE
        inner = [t for _, t in (c for c in (condition_tree(n) for n in node.lookups.values()) if c is not None)]
        # A reference with lookups (4b.3a) needs its lookups' text as well as its own cell; the
        # lookups come first, so a choice between equals takes them, not the wide outer read.
        return (strength, ("and", inner + [node])) if inner else (strength, node)
    if isinstance(node, Neg):
        return condition_tree(node.operand)
    existence = "all" if isinstance(node, BinOp) and node.op == "*" else "any" if isinstance(node, BinOp) else REGISTRY[node.name].existence
    if existence == "first":
        return condition_tree(node.args[0])
    if existence == "none":
        return None
    parts = [node.left, node.right] if isinstance(node, BinOp) else list(node.args)
    if existence == "branches":
        parts = parts[1:]
    sides = [c for c in (condition_tree(p) for p in parts) if c is not None]
    if not sides:
        # if(condition, 1, 0): no branch reads a cell, so the condition decides.
        return condition_tree(node.args[0]) if existence == "branches" else None
    strongest = max(s for s, _ in sides)
    kept = [t for s, t in sides if s == strongest]
    if len(kept) == 1:
        return (strongest, kept[0])
    return (strongest, ("and" if existence == "all" else "or", kept))


def stets(node, ev) -> bool:
    """Does the rule stet at the cell: do the conditions it takes lead to stet (4b.2c)? ev
    evaluates a node at the cell. Only the conditions on the way are evaluated."""
    while True:
        if isinstance(node, Stet):
            return True
        if not isinstance(node, Call):
            return False
        if node.name == "if":
            node = node.args[1] if ev(node.args[0]) != 0 else node.args[2]
        elif node.name == "ifempty":
            if ev(node.args[0]) != 0:
                return False
            node = node.args[1]
        else:
            return False


def holds(tree, nonempty) -> bool:
    if isinstance(tree, Ref):
        return bool(nonempty(tree))
    op, parts = tree
    return all(holds(p, nonempty) for p in parts) if op == "and" else any(holds(p, nonempty) for p in parts)


def tree_drivers(tree, cheapest) -> List[Ref]:
    """References such that the condition needs at least one of them non-empty: an "and" needs
    only one part's (cheapest picks it from the parts' lists), an "or" every part's."""
    if isinstance(tree, Ref):
        return [tree]
    op, parts = tree
    lists = [tree_drivers(p, cheapest) for p in parts]
    return cheapest(lists) if op == "and" else [r for refs in lists for r in refs]


def ref_fan_positions(cube: "Cube", ref: "Ref") -> List[int]:
    """Positions of the rule's cube a driver cell fans out over: the dimensions a same-cube
    reference names; for another cube, every dimension it does not carry over (4b.0)."""
    if ref.same_cube:
        return list(ref.overrides) + list(ref.lookups)
    carried = {mine for theirs, mine in ref.shared if theirs not in ref.overrides}
    return [p for p in range(len(cube.dims)) if p not in carried]


def target_leaf_count(cube: "Cube", target_sets: Mapping[int, FrozenSet[int]], pos: int) -> int:
    dim = cube.dims[pos]
    allowed = target_sets.get(pos)
    return sum(1 for e in (allowed if allowed is not None else dim.leaf_ids) if dim.is_leaf(e))


def _check_fan(model: "Model", name: str, level: str, cube: "Cube", target_sets: Mapping[int, FrozenSet[int]], expr) -> None:
    """A rule driven by other cubes fans each driver cell out over the dimensions it does not
    share, and a rule of constants alone covers its target (4b.0): either is refused past the
    model's max_rule_fan_cells, before any cell is made."""
    if level == "totals_only":
        return
    limit = int(model.settings.get("max_rule_fan_cells", SETTINGS["max_rule_fan_cells"]))  # type: ignore[call-overload]
    found = condition_tree(expr)
    if found is not None and found[0] == SAME_CUBE:
        return  # same-cube drivers: as before 4b.0, no fan check

    def size(positions):
        n = 1
        for p in positions:
            n *= target_leaf_count(cube, target_sets, p)
        return n

    def spell(positions):
        return " x ".join(cube.dims[p].name for p in positions)

    if found is None:
        positions = [p for p in range(len(cube.dims)) if target_leaf_count(cube, target_sets, p) > 1]
        n = size(range(len(cube.dims)))
        if n > limit:
            raise RuleError(f"Rule '{name}' reads no cells, so it would calculate every cell of its target: {n:,} cells "
                            f"({spell(positions)}), over this model's limit of {limit:,} (its max_rule_fan_cells setting).",
                            suggestion="Narrow the rule's target, or multiply by a cell that says where the rule applies, "
                                       "such as a flag in another cube.")
        return
    drivers = tree_drivers(found[1], lambda lists: min(lists, key=lambda refs: sum(size(ref_fan_positions(cube, r)) for r in refs)))
    for ref in drivers:
        positions = ref_fan_positions(cube, ref)
        n = size(positions)
        if n > limit:
            shown = [p for p in positions if target_leaf_count(cube, target_sets, p) > 1]
            raise RuleError(f"In rule '{name}', each cell of cube '{ref.cube.name}' would make up to {n:,} cells "
                            f"({spell(shown)}), over this model's limit of {limit:,} (its max_rule_fan_cells setting).",
                            suggestion="Name elements for those dimensions in the rule's target or the reference, read a cube that "
                                       "shares more of this cube's dimensions, or raise settings.max_rule_fan_cells.")


def _has_stet(node) -> bool:
    if isinstance(node, Stet):
        return True
    if isinstance(node, BinOp):
        return _has_stet(node.left) or _has_stet(node.right)
    if isinstance(node, Neg):
        return _has_stet(node.operand)
    if isinstance(node, Call):
        return any(_has_stet(a) for a in node.args)
    return False


def text_stets(text: str, fmt: int) -> bool:
    """Does the rule's text use stet (Model.compile_rules makes the cube's companion first)? A
    rule that does not parse says no here and fails when it compiles."""
    try:
        return _has_stet(parse_rule(text, fmt)[3])
    except RuleError:
        return False


def _check_stet(rule: str, node, tail: bool = True) -> None:
    """stet stands only where the rule's result is decided: the whole expression's branches
    of if (b and c) and ifempty (b), nested any depth; never inside arithmetic or a condition."""
    if isinstance(node, Stet):
        if not tail:
            raise RuleError(f"Rule '{rule}' uses stet inside a calculation; stet can only be a branch of if or ifempty.",
                            suggestion="Write it as a whole branch, as in if(Version = \"Actual\", stet, [Units] * [Price]).")
        return
    if isinstance(node, Call) and node.name in ("if", "ifempty"):
        branches = node.args[1:]
        for a in node.args:
            _check_stet(rule, a, tail and any(a is b for b in branches))
        return
    for child in ([node.left, node.right] if isinstance(node, BinOp) else [node.operand] if isinstance(node, Neg)
                  else node.args if isinstance(node, Call) else []):
        _check_stet(rule, child, False)


def _held_ref(model: Model, cube: Cube, ref: Ref, rule: str) -> None:
    """input([X]): point the resolved reference at the companion of the cube it reads."""
    from .model import input_cube_name
    read = ref.cube  # type: ignore[union-attr]
    companion = model.cubes.get(input_cube_name(read.name))  # type: ignore[union-attr]
    if companion is None:
        raise RuleError(f"Rule '{rule}' reads input(...) of cube '{read.name}', which has no rule with stet, so it holds no "  # type: ignore[union-attr]
                        "inputs under rule cells.",
                        suggestion="input([X]) reads the input held under a rule cell that stets; read [X] itself for an ordinary input.")
    if ref.same_cube:
        ref.shared = [(p, p) for p in range(len(cube.dims)) if p not in ref.overrides]
    ref.cube_name = companion.name
    ref.cube = companion


def compile_rights(model: Model, cube: Cube, text: str, what: str) -> Rule:
    """A rights rule (rights_rules.py) as a rule of its cube for every cell: an empty target, its
    results the right names turned into numbers."""
    return compile_rule(model, cube, f"rule rights for all: [] = {text}", rights=what)


def compile_rule(model: Model, cube: Cube, text: str, description: Optional[str] = None, rights: Optional[str] = None) -> Rule:
    from .model import input_cube_name
    if rights is not None:
        name, level, target, expr = _parse_rule_1(text)
        from .rights_rules import rights_results  # local import avoids a cycle
        expr = rights_results(expr, rights)
    else:
        name, level, target, expr = parse_rule(text, getattr(model, "format", 0))
    _resolve_ref(model, cube, target, name, target=True)
    refs = _walk_refs(expr)
    for ref in refs:
        _resolve_ref(model, cube, ref, name)
        if ref.held:
            _held_ref(model, cube, ref, name)
    expr, kind = _typed(cube, name, expr)
    _need_number(cube, name, kind)
    _check_allocate(name, level, expr)
    if level != "totals_only" and _has_leaves(expr):
        raise RuleError(f"Rule '{name}' reads the leaves under a total (avgleaves, countleaves or lastleaf), so it goes in a rule for totals.",
                        suggestion=f"Write it as: rule {name} for totals: <target> = <expression>.")
    stet_ref = None
    if _has_stet(expr):
        if isinstance(expr, Stet):
            raise RuleError(f"Rule '{name}' is stet everywhere, so it calculates nothing.",
                            suggestion="Delete the rule, or stet only in a branch: if(<condition>, stet, <calculation>).")
        _check_stet(name, expr)
        companion = model.cubes[input_cube_name(cube.name)]
        stet_ref = Ref(companion.name, [], "", cube=companion, shared=[(p, p) for p in range(len(cube.dims))])
        refs = refs + [stet_ref]
    target_sets: Dict[int, FrozenSet[int]] = {}
    for pos, given in target.overrides.items():
        dim = cube.dims[pos]
        cells: FrozenSet[int] = frozenset()
        for eid in given if isinstance(given, list) else [given]:
            # for leaves: a total stands for its leaves; for totals and for all: exactly the
            # element named, as a rule's target does in other planning tools (the user, Nov 20).
            cells |= dim.leaf_set_under(eid) if level == "leaf_only" else frozenset([eid])
        target_sets[pos] = cells
    if rights is None:  # a rights rule stores nothing: it is worked out per combination it varies over (rights_rules.py)
        _check_no_text(name, cube, target_sets, refs)
        _check_fan(model, name, level, cube, target_sets, expr)
    return Rule(name, level, " ".join(text.split()), target, expr, refs, target_sets, description, stet_ref)


NUMBER = ("number",)


def _need_number(cube: Cube, rule: str, kind) -> None:
    if kind[0] == "element":
        dim = cube.dims[kind[1]]
        raise RuleError(f"Rule '{rule}' uses {dim.name}, an element, where a number is expected.",
                        suggestion=f'Compare an element with = or <>, as in {dim.name} = "{dim.elements[0].name}", '
                                   "or test it with isleaf, level or isancestor.")
    if kind[0] == "text":
        raise RuleError(f"Rule '{rule}' uses the name \"{kind[1]}\" where a number is expected.",
                        suggestion='A quoted name is an element: compare it with a dimension, as in Cost Centre = "CC1".')


def _dimension(cube: Cube, rule: str, name: str) -> int:
    from .model import normalise
    for pos, dim in enumerate(cube.dims):
        if normalise(dim.name) == normalise(name):
            return pos
    raise RuleError(f"Rule '{rule}' names '{name}', which is not a dimension of cube '{cube.name}'.",
                    closest(name, [d.name for d in cube.dims]) or [d.name for d in cube.dims],
                    "Element names go inside square brackets, for example [Revenue]; a dimension's name stands for the cell's element in it.")


def _element_in(cube: Cube, rule: str, pos: int, text: str) -> Elem:
    dim = cube.dims[pos]
    try:
        return Elem(dim.name, pos, dim.resolve(text).id)
    except ModelError as exc:
        raise RuleError(f"In rule '{rule}': {exc.problem}", exc.valid_options, exc.suggestion) from None


def _element_anywhere(cube: Cube, rule: str, text: str) -> Elem:
    """A quoted name with no dimension beside it: "Dim:Element", or the one dimension that has it."""
    from .model import normalise
    if ":" in text:
        head, rest = text.split(":", 1)
        for pos, dim in enumerate(cube.dims):
            if normalise(dim.name) == normalise(head):
                return _element_in(cube, rule, pos, rest.strip())
    found = [pos for pos, dim in enumerate(cube.dims) if dim.has(text)]
    if len(found) == 1:
        return _element_in(cube, rule, found[0], text)
    if not found:
        raise RuleError(f"In rule '{rule}', \"{text}\" is not an element of any dimension of cube '{cube.name}'.",
                        closest(text, [e.name for d in cube.dims for e in d.elements]),
                        "Check the spelling, or use search_elements to find the right name.")
    raise RuleError(f"In rule '{rule}', \"{text}\" is an element of more than one dimension.",
                    [f"{cube.dims[p].name}:{text}" for p in found], "Name the dimension, as in \"Dim:Element\".")


def _typed(cube: Cube, rule: str, node):
    """The node with quoted names resolved to elements, and its kind: ("number",), ("element",
    position) or ("text", name), a quoted name not yet placed. Refuses a mix (4b.2b)."""
    if isinstance(node, Ref):
        if _reads_date_attribute(node):
            node.reads_text = True
            return DateOf(node), NUMBER  # a date attribute reads as its day number (4b.3)
        return node, (("textref", node) if _reads_text_cells(node) else NUMBER)
    if isinstance(node, DateCall):
        arg, kind = _typed(cube, rule, node.arg)
        if isinstance(arg, DateOf):
            arg.explicit = True
            return arg, NUMBER
        if kind[0] != "textref":
            raise RuleError(f"Rule '{rule}' gives date something that is not text; it takes a quoted date or a text read.",
                            suggestion='Write date("2025-11-13") or date(attr(Employee, "Start")).')
        kind[1].reads_text = True
        return DateOf(kind[1], True), NUMBER
    if isinstance(node, (Num, Stet)):
        return node, NUMBER
    if isinstance(node, Parent):
        node.pos = _dimension(cube, rule, node.dim_name)
        dim = cube.dims[node.pos]
        node.dim_name = dim.name
        node.fill(dim)
        return node, ("element", node.pos)
    if isinstance(node, Text):
        return node, ("text", node.value)
    if isinstance(node, Elem):
        node.pos = _dimension(cube, rule, node.dim_name)
        node.dim_name = cube.dims[node.pos].name
        return node, ("element", node.pos)
    if isinstance(node, Neg):
        node.operand, kind = _typed(cube, rule, node.operand)
        _need_number(cube, rule, kind)
        return node, NUMBER
    if isinstance(node, BinOp):
        node.left, left = _typed(cube, rule, node.left)
        _need_number(cube, rule, left)
        node.right, right = _typed(cube, rule, node.right)
        _need_number(cube, rule, right)
        return node, NUMBER
    if node.name in LEAF_FUNCTIONS:  # reads the leaves under the cell (rules for totals; compile_rule checks)
        first = node.args[0]
        if not isinstance(first, Ref) or not first.same_cube or first.held or first.lookups or _reads_text_cells(first):
            raise RuleError(f"Rule '{rule}' gives {node.name} something other than a number cell of this cube; it reads the leaves under a total of one.",
                            suggestion=f"Give it a reference to this cube, as in {REGISTRY[node.name].example}.")
        pos = None
        if node.name == "lastleaf":
            second, kind = _typed(cube, rule, node.args[1])
            if kind[0] != "element" or not isinstance(second, Elem) or second.eid is not None:
                raise RuleError(f"Rule '{rule}' gives lastleaf something other than a dimension's name as its second argument.",
                                suggestion=f"Name the dimension whose last leaf it reads: {REGISTRY[node.name].example}.")
            pos = second.pos
        first.leaves = True
        return Leaves(LEAF_FUNCTIONS[node.name], first, pos), NUMBER
    f = REGISTRY[node.name]
    typed = [_typed(cube, rule, a) for a in node.args]
    if f.takes_elements:
        first, kind = typed[0]
        if kind[0] == "textref":
            raise RuleError(f"Rule '{rule}' gives {node.name} a text read; it takes an element.",
                            suggestion=f'Give it a dimension\'s name or a quoted element: {f.example}. A text read can be its second argument, as in isancestor("Total", attr(Employee, "Cost Centre")).')
        if kind[0] == "text":
            first = _element_anywhere(cube, rule, kind[1])
        elif kind[0] != "element":
            raise RuleError(f"Rule '{rule}' gives {node.name} a number; it takes an element.",
                            suggestion=f'Give it a dimension\'s name (the cell\'s element) or a quoted element: {f.example}.')
        args = [first]
        if f.name == "isancestor":
            # isancestor("Total") tests the cell's own element in Total's dimension.
            second, kind = typed[1] if len(typed) > 1 else (Elem(cube.dims[first.pos].name, first.pos), ("element", first.pos))
            if kind[0] == "text":
                second = _element_in(cube, rule, first.pos, kind[1])
            elif kind[0] == "textref":
                second = _as_lookup(kind[1], first.pos)
            elif kind != ("element", first.pos):
                raise RuleError(f"Rule '{rule}' asks isancestor about an element that is not in {cube.dims[first.pos].name}.",
                                suggestion=f"Both arguments are elements of one dimension: isancestor(\"{cube.dims[first.pos].elements[0].name}\", {cube.dims[first.pos].name}).")
            args.append(second)
        node.args = args
        return node, NUMBER
    kinds = [k for _, k in typed]
    if f.compares_elements and any(k[0] == "textref" for k in kinds):
        return _text_comparison(cube, rule, node, typed)
    if f.compares_elements and any(k[0] != "number" for k in kinds):
        (left, lk), (right, rk) = typed
        if lk[0] == "text" and rk[0] == "text":
            raise RuleError(f"Rule '{rule}' compares two quoted names.",
                            suggestion='Compare a dimension with a name, as in Cost Centre = "CC1".')
        if lk[0] == "text":
            (left, lk), (right, rk) = (right, rk), (left, lk)
            swapped = True
        else:
            swapped = False
        if lk[0] != "element":
            raise RuleError(f"Rule '{rule}' compares a number with an element.",
                            suggestion='Compare an element with an element: Cost Centre = "CC1".')
        if rk[0] == "text":
            right = _element_in(cube, rule, lk[1], rk[1])
        elif rk != lk:
            other = "a number" if rk[0] == "number" else f"an element of {cube.dims[rk[1]].name}"
            raise RuleError(f"Rule '{rule}' compares an element of {cube.dims[lk[1]].name} with {other}.",
                            suggestion="Compare two elements of one dimension.")
        node.args = [right, left] if swapped else [left, right]
        return node, NUMBER
    for _, k in typed:
        _need_number(cube, rule, k)
    node.args = [a for a, _ in typed]
    return node, NUMBER


def _reads_date_attribute(ref: Ref) -> bool:
    """Does the reference read a date attribute (an attribute cube's cell of a date attribute)?"""
    cube = ref.cube
    return cube is not None and cube.kind == "attribute" and isinstance(ref.overrides.get(1), int) \
        and ref.overrides[1] >= 0 and cube.attribute_kind(ref.overrides[1]) == "date"


def _reads_text_cells(ref: Ref) -> bool:
    """Does the reference read text cells wherever it reads (its named elements say so)?"""
    sets = {p: frozenset([e]) for p, e in ref.overrides.items() if isinstance(e, int)}
    return _text_element(ref.cube, sets) is not None and _all_text(ref.cube, sets)  # type: ignore[arg-type]


def _all_text(cube: Cube, sets: Mapping[int, FrozenSet[int]]) -> bool:
    """Is every cell the box can reach a text cell (the first type dimension with a type decides)?"""
    for pos in cube.type_dimensions:
        dim = cube.dims[pos]
        allowed = sets[pos] if pos in sets else range(len(dim.elements))
        types = [dim.elements[e].numeric_type for e in allowed]
        if all(t is not None for t in types):
            return all(t.kind == "text" for t in types)  # type: ignore[union-attr]
    return False


def _as_lookup(ref: Ref, pos: int) -> Lookup:
    ref.reads_text = True
    return Lookup(ref, pos)


def _text_comparison(cube: Cube, rule: str, node: Call, typed):
    """= or <> with a text read (4b.3a): against an element (the text names an element of its
    dimension) or a quoted text (the two compare as names do: case and spacing aside)."""
    (left, lk), (right, rk) = typed
    if lk[0] != "textref":
        (left, lk), (right, rk) = (right, rk), (left, lk)
    if rk[0] == "textref":
        raise RuleError(f"Rule '{rule}' compares two text reads.",
                        suggestion='Compare a text read with an element or a quoted text: attr(Account, "Type") = "Revenue".')
    if rk[0] == "number":
        raise RuleError(f"Rule '{rule}' compares a text read with a number.",
                        suggestion='Compare it with an element or a quoted text: attr(Account, "Type") = "Revenue".')
    if rk[0] == "element":
        node.args = [_as_lookup(lk[1], rk[1]), right]
        return node, NUMBER
    lk[1].reads_text = True
    return TextIs(lk[1], rk[1], node.name == "<>"), NUMBER


def _text_element(cube: Cube, sets: Mapping[int, FrozenSet[int]]) -> Optional[str]:
    """A text element whose cells the given box can reach, as 'Dimension:Element', or None.
    A cell's type comes from the first type dimension whose element has a type, so a text
    element counts only if the earlier type dimensions can leave the type open."""
    for pos in cube.type_dimensions:
        dim = cube.dims[pos]
        allowed = sets[pos] if pos in sets else range(len(dim.elements))
        types = [(e, dim.elements[e].numeric_type) for e in allowed]
        text = [e for e, t in types if t is not None and t.kind == "text"]
        if text:
            return f"{dim.name}:{dim.elements[min(text)].name}"
        if all(t is not None for _, t in types):
            return None
    return None


def _check_no_text(name: str, cube: Cube, target_sets: Dict[int, FrozenSet[int]], refs: List[Ref]) -> None:
    """Text cells hold input only: a rule may neither calculate nor read them (string rules come later)."""
    hit = _text_element(cube, target_sets)
    if hit:
        raise RuleError(f"Rule '{name}' targets text cells ({hit}); rules cannot calculate text yet.",
                        suggestion="Narrow the target to numeric elements, for example by naming the measure it calculates.")
    for ref in refs:
        if ref.reads_text:
            continue  # read as text: a lookup, or a text comparison (4b.3a)
        other = ref.cube
        if ref.same_cube:
            sets = {**target_sets, **{p: frozenset([e]) for p, e in ref.overrides.items()}}
        else:
            sets = {p: frozenset([e]) for p, e in ref.overrides.items()}
            for ref_pos, my_pos in ref.shared:
                if my_pos in target_sets:
                    sets[ref_pos] = target_sets[my_pos]
        hit = _text_element(other, sets)
        if hit:
            raise RuleError(f"Rule '{name}' reads text cells ({hit}) in cube '{other.name}'; rules cannot read text yet.",
                            suggestion="Name a numeric element in the reference, or narrow the rule's target so the reference cannot reach text.")


Box = Dict[int, FrozenSet[int]]  # cells as one element set per dimension; an absent dimension means any element


def _subtract(box: Box, other: Box, universe: List[FrozenSet[int]]) -> List[Box]:
    """box minus other, as disjoint boxes."""
    if any(pos in box and pos in other and not (box[pos] & other[pos]) for pos in range(len(universe))):
        return [box]
    pieces: List[Box] = []
    rest = dict(box)
    for pos, allowed in other.items():
        current = rest.get(pos, universe[pos])
        outside = current - allowed
        if outside:
            pieces.append({**rest, pos: frozenset(outside)})
        rest[pos] = frozenset(current & allowed)
    return pieces


def effective_regions(cube: Cube, rules: List[Rule]) -> Dict[str, List[Box]]:
    """The cells each rule actually calculates: its target, less the cells an earlier rule claims
    (the first matching rule wins). An earlier leaf_only rule claims only
    leaf cells, so it is subtracted only from leaf_only rules (whose cells are all leaves); an
    earlier totals_only rule claims only totals, so it is subtracted only from totals_only rules."""
    every = [frozenset(range(len(d.elements))) for d in cube.dims]
    leaves = [frozenset(d.leaf_ids) for d in cube.dims]
    regions: Dict[str, List[Box]] = {}
    for i, rule in enumerate(rules):
        universe = leaves if rule.level == "leaf_only" else every  # a leaf_only rule's cells are all leaves
        boxes: List[Box] = [dict(rule.target_sets)]
        for earlier in rules[:i]:
            if earlier.level != "all_levels" and earlier.level != rule.level:
                continue
            boxes = [piece for b in boxes for piece in _subtract(b, earlier.target_sets, universe)]
            if not boxes:
                break
        regions[rule.name] = boxes
    return regions


def _ref_region(cube: Cube, box: Box, ref: Ref, leaf_only: bool) -> Box:
    """Cells a same-cube reference may read from the cells of box, per dimension. A leaf_only
    rule's cells are all leaves, so a dimension the reference keeps is read at leaves only."""
    region: Box = {}
    for pos in range(len(cube.dims)):
        if pos in ref.lookups:
            continue  # a lookup may read any element (4b.3a)
        if pos in ref.overrides:
            region[pos] = cube.dims[pos].descendants(ref.overrides[pos])
        elif pos in box:
            region[pos] = frozenset().union(*(cube.dims[pos].descendants(e) for e in box[pos]))
        elif leaf_only:
            region[pos] = frozenset(cube.dims[pos].leaf_ids)
    return region


def _overlaps(region: Box, target: Box) -> bool:
    for pos, allowed in region.items():
        if pos in target and not (allowed & target[pos]):
            return False
    return True


def ref_shift(ref: Ref) -> Optional[Tuple[int, int]]:
    """A same-cube reference that reads along one dimension only by prev() or next() (4b.4):
    (its position, -1 back or +1 forward); None for any other reference."""
    if len(ref.lookups) != 1:
        return None
    (pos, node), = ref.lookups.items()
    if isinstance(node, Parent) and node.fn in ("prev", "next"):
        return pos, -1 if node.fn == "prev" else 1
    return None


def rule_dependencies(cube: Cube, rules: List[Rule]) -> Dict[str, List[str]]:
    """For each rule, the rules whose cells its same-cube references may read (both taken as
    the cells each rule actually calculates, after earlier rules claim theirs)."""
    return {name: list(dict.fromkeys(d for d, _ in edges)) for name, edges in rule_dependency_edges(cube, rules).items()}


def rule_dependency_edges(cube: Cube, rules: List[Rule]) -> Dict[str, List[Tuple[str, Optional[Tuple[int, int]]]]]:
    """rule_dependencies with each edge's shift (ref_shift), an edge per reference that makes it."""
    regions = effective_regions(cube, rules)
    deps: Dict[str, List[Tuple[str, Optional[Tuple[int, int]]]]] = {}
    for rule in rules:
        deps[rule.name] = []
        for ref in rule.refs:
            if not ref.same_cube:
                continue
            for box in regions[rule.name]:
                region = _ref_region(cube, box, ref, rule.level == "leaf_only")
                # A read of leaf cells only cannot reach a totals_only rule's cells.
                all_leaves = len(region) == len(cube.dims) and all(
                    cells <= cube.dims[pos].leaf_set_under_all() for pos, cells in region.items())
                for other in rules:
                    if other.level == "totals_only" and (all_leaves or ref.leaves):  # avgleaves & co. read stored leaves only
                        continue
                    edge = (other.name, ref_shift(ref))
                    if edge not in deps[rule.name] and any(_overlaps(region, b) for b in regions[other.name]):
                        deps[rule.name].append(edge)
    return deps


def _check_cycles(cube: Cube, rules: List[Rule]) -> None:
    """Rules may read each other only along a dimension, one way (4b.4): every cell then reads
    earlier (or later) cells, and the chain ends at the first period. So no cycle of unshifted
    reads, and in each group of rules that read each other, every shifted read goes the same
    way along the same dimension."""
    edges = rule_dependency_edges(cube, rules)
    deps = {name: [d for d, shift in es if shift is None] for name, es in edges.items()}
    _check_unshifted_cycles(cube, rules, deps)
    order = {r.name: k for k, r in enumerate(rules)}
    for group in _strong_groups([r.name for r in rules], {n: [d for d, _ in es] for n, es in edges.items()}):
        shifts = {s for n in group for d, s in edges[n] if s is not None and d in group}
        if len(shifts) > 1:
            names = sorted(group, key=order.__getitem__)
            raise RuleError(f"Rules in cube '{cube.name}' read each other along more than one dimension or direction: {', '.join(names)}.",
                            suggestion="Rules that read each other must do so along one dimension, one way: all with prev() or all with next() on it.")
        if shifts:
            _refuse_totals_along(cube, rules, group, next(iter(shifts))[0], order)


def _reads_total_at(cube: Cube, ref: Ref, pos: int) -> bool:
    """Does a same-cube reference read a total of the dimension at `pos`: parent() on it, or a
    consolidated element named there?"""
    node = ref.lookups.get(pos)
    if isinstance(node, Parent) and node.fn == "parent":
        return True
    return pos in ref.overrides and not cube.dims[pos].is_leaf(ref.overrides[pos])


def _refuse_totals_along(cube: Cube, rules: List[Rule], group: set, pos: int, order: Dict[str, int]) -> None:
    """Rules reading each other along a dimension by prev() (or next()) end at the first period,
    unless one of them reads a total of that dimension from the others: a total holds later periods
    too (Q1 holds March), so a cell reads itself and recalculates without end (Nov 29: a rule in
    Claude Desktop hung the server). Refused, naming the rule and its reference."""
    regions = effective_regions(cube, rules)
    for rule in sorted((r for r in rules if r.name in group), key=lambda r: order[r.name]):
        for ref in rule.refs:
            if not ref.same_cube or ref_shift(ref) is not None or not _reads_total_at(cube, ref, pos):
                continue
            for box in regions[rule.name]:
                region = _ref_region(cube, box, ref, rule.level == "leaf_only")
                if any(_overlaps(region, b) for other in group for b in regions[other]):
                    dim = cube.dims[pos].name
                    names = sorted(group, key=order.__getitem__)
                    node = ref.lookups.get(pos)
                    read = node.label() if isinstance(node, Parent) else cube.dims[pos].elements[ref.overrides[pos]].name
                    raise RuleError(
                        f"Rules in cube '{cube.name}' read each other along {dim} ({', '.join(names)}), and rule '{rule.name}' reads a total of {dim} "
                        f"from them ({dim}:{read}): a total holds later {dim} elements too, so its cells would read themselves.",
                        suggestion=f"Read the {dim} total from a cube or measure these rules do not calculate, or add up the earlier elements with prev().")


def _strong_groups(names: List[str], deps: Dict[str, List[str]]) -> List[set]:
    """Groups of rules that read each other (strongly connected, two or more, or one reading itself)."""
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    stack: List[str] = []
    on: set = set()
    out: List[set] = []

    def visit(v: str) -> None:
        index[v] = low[v] = len(index)
        stack.append(v)
        on.add(v)
        for w in deps[v]:
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            group = set()
            while True:
                w = stack.pop()
                on.discard(w)
                group.add(w)
                if w == v:
                    break
            if len(group) > 1 or v in deps[v]:
                out.append(group)

    for n in names:
        if n not in index:
            visit(n)
    return out


def _check_unshifted_cycles(cube: Cube, rules: List[Rule], deps: Dict[str, List[str]]) -> None:
    state: Dict[str, int] = {}
    path: List[str] = []

    def visit(name: str) -> None:
        state[name] = 1
        path.append(name)
        for dep in deps[name]:
            if state.get(dep) == 1:
                cycle = path[path.index(dep):] + [dep]
                regions = effective_regions(cube, rules)
                by = {r.name: r for r in rules}
                whys, totals = [], []
                for a, b in zip(cycle, cycle[1:]):
                    found = _edge_why(cube, by[a], regions[a], cube, by[b], regions[b])
                    if found:
                        text, total = _why_text(cube, *found, a, b)
                        whys.append(text)
                        totals += [total] if total else []
                raise RuleError(f"Rules in cube '{cube.name}' form a cycle: {' -> '.join(cycle)}. " + " ".join(whys),
                                suggestion=_fix_text(totals, False))
            if state.get(dep) is None:
                visit(dep)
        path.pop()
        state[name] = 2

    for rule in rules:
        if state.get(rule.name) is None:
            visit(rule.name)


def _ref_text(ref: Ref) -> str:
    return f"{ref.cube_name}![{ref.content}]" if ref.cube_name else f"[{ref.content}]"


def _edge_why(cube: Cube, rule: Rule, boxes: List[Box], read: Cube, other: Rule, other_boxes: List[Box], link=None, link_cube: Optional[Cube] = None):
    """Why rule (of cube, calculating boxes) reads cells other (of read, calculating
    other_boxes) calculates: the first reference, and the cells it reads, that overlap one of
    other's boxes, as (ref, region, box); through link when given (a read of link_cube)."""
    for ref in rule.refs:
        if ref.held:
            continue
        target = cube if ref.same_cube else ref.cube
        if target is None or (link is None and target.name != read.name) or (link is not None and target.name != link_cube.name):
            continue
        for box in boxes:
            region = _read_region(cube, box, ref, rule.level == "leaf_only")
            if link is not None:
                region = link_source_region(link, link_cube, region, read)
            else:
                all_leaves = len(region) == len(read.dims) and all(cells <= read.dims[pos].leaf_set_under_all() for pos, cells in region.items())
                if other.level == "totals_only" and (all_leaves or ref.leaves):
                    continue
            for ob in other_boxes:
                if _overlaps(region, ob):
                    return ref, region, ob
    return None


def _why_text(read: Cube, ref: Ref, region: Box, box: Box, a: str, b: str, through: str = "", pins: Optional[Mapping[int, int]] = None):
    """The sentence for one step of a cycle, and a fix when the reference (or the link it reads
    through, pins: position in read -> element) reads a total that holds the cells:
    (sentence, (total, element, other parts, pinned dimension or None) or None)."""
    cells, found = [], []
    for pos in sorted(box):
        dim = read.dims[pos]
        both = box[pos] & region[pos] if pos in region else box[pos]
        if not both:
            continue
        x = min(both)
        cells.append(f"{dim.name}:{dim.elements[x].name}")
        pinned = pins is not None and pos in pins
        over = pins[pos] if pinned else ref.overrides.get(pos) if pins is None and read is (ref.cube or read) else None
        if over is not None and over >= 0 and over != x and not dim.elements[over].is_leaf and x in dim.descendants(over):
            def parts(e: int) -> List[str]:  # the parts of e that leave x out, down to x
                out: List[str] = []
                for c, _ in dim.elements[e].children:
                    if c != x:
                        out += parts(c) if x in dim.descendants(c) else [dim.elements[c].name]
                return out

            found.append((dim.elements[over].name, dim.elements[x].name, parts(over), dim.name if pinned else None))
    whose = "cells it calculates itself" if a == b else f"cells that '{b}' calculates"
    text = f"'{a}' reads {_ref_text(ref)}{through}, which includes {whose} ({read.name}: {', '.join(cells)})"
    pinned = [f"{t[3]}:{t[0]}, a total that includes {t[1]}" for t in found if t[3]]
    plain = [f"{t[0]} is a total that includes {t[1]}" for t in found if not t[3]]
    if pinned:
        text += "; the link pins " + ", and ".join(pinned)
    if plain:
        text += "; " + ", and ".join(plain)
    return text + ".", (found[0] if found else None)


def _fix_text(totals: list, links: bool) -> str:
    options = []
    for name, x, parts, pinned in totals[:1]:
        shown = ", ".join(parts[:8]) + (f" and {len(parts) - 8} more" if len(parts) > 8 else "")
        verb = f"pin the link's {pinned} to" if pinned else "read"
        options.append(f"{verb} the other parts of {name} instead ({shown}), or a total in another hierarchy that leaves {x} out"
                       if parts else f"{verb} a total in another hierarchy that leaves {x} out")
    options.append("narrow the rule's target, or the reference, so the cells it reads are not ones it (or a rule it depends on) calculates")
    options.append("if the value should come from an earlier period, read it with prev() along that dimension, e.g. [Closing, Period:prev(Period)]")
    if links:
        options.append("change a link's pins so it reads other cells")
    return "To fix it: " + "; ".join(f"({i}) {o}" for i, o in enumerate(options, 1)) + "."



def _read_region(cube: Cube, box: Box, ref: Ref, leaf_only: bool) -> Box:
    """Cells of the cube a reference reads (its own cube or another) from the cells of box, per
    position in that cube; a position left out may be any element."""
    if ref.same_cube:
        return _ref_region(cube, box, ref, leaf_only)
    other, mine, region = ref.cube, dict(ref.shared), {}
    for pos, dim in enumerate(other.dims):
        if pos in ref.lookups:
            continue  # any element
        if pos in ref.overrides:
            if ref.overrides[pos] >= 0:
                region[pos] = dim.descendants(ref.overrides[pos])
        elif pos in mine:
            if mine[pos] in box:
                region[pos] = frozenset().union(*(dim.descendants(e) for e in box[mine[pos]]))
            elif leaf_only:
                region[pos] = frozenset(dim.leaf_ids)
    return region


Node = Tuple[str, ...]
Shift = Optional[Tuple[str, int]]


class ModelGraph:
    """A model's rules as a graph (check_model_cycles, check_models_cycles): the cells each rule
    calculates (regions, per cube and rule), the rules each reads in this model (edges, with the
    shift of a prev()/next() read, by dimension name), and its reads of link cubes (reads: the
    rule, the link cube, the cells read there and the shift), which only the server can follow."""

    def __init__(self, model: Model) -> None:
        cubes = [c for c in model.cubes.values() if c.rules and not c.deleted]
        self.cubes = {c.name: c for c in cubes}
        self.regions = {c.name: effective_regions(c, c.rules) for c in cubes}
        self.nodes: List[Node] = [(c.name, r.name) for c in cubes for r in c.rules]
        self.edges: Dict[Node, List[Tuple[Node, Shift]]] = {n: [] for n in self.nodes}
        self.reads: List[Tuple[Node, Cube, dict, Shift]] = []
        for cube in cubes:
            for rule in cube.rules:
                me = (cube.name, rule.name)
                for ref in rule.refs:
                    read = cube if ref.same_cube else ref.cube
                    if read is None or ref.held:
                        continue  # the inputs held under rule cells
                    shift = ref_shift(ref)
                    shift = (read.dims[shift[0]].name, shift[1]) if shift else None
                    link = read.kind == "link" and not read.deleted
                    if not link and read.name not in self.cubes:
                        continue  # a cube without rules
                    for box in self.regions[cube.name][rule.name]:
                        region = _read_region(cube, box, ref, rule.level == "leaf_only")
                        if link:
                            self.reads.append((me, read, region, shift))
                            continue
                        all_leaves = len(region) == len(read.dims) and all(
                            cells <= read.dims[pos].leaf_set_under_all() for pos, cells in region.items())
                        for other in read.rules:
                            if other.level == "totals_only" and (all_leaves or ref.leaves):
                                continue
                            edge = ((read.name, other.name), shift)
                            if edge not in self.edges[me] and any(_overlaps(region, b) for b in self.regions[read.name][other.name]):
                                self.edges[me].append(edge)

    def rules_reading(self, cube: str, region: dict) -> List[Node]:
        """The rules of cube whose cells overlap region (cells of that cube, by position)."""
        if cube not in self.cubes:
            return []
        return [(cube, r.name) for r in self.cubes[cube].rules if any(_overlaps(region, b) for b in self.regions[cube][r.name])]


def _refuse_cycles(nodes: List[Node], edges: Dict[Node, List[Tuple[Node, Shift]]], label, cycle_problem, shifts_problem, explain, links: bool) -> None:
    """No cycle of unshifted reads; in each group that reads each other, every shifted read the
    same way along the same dimension (as _check_cycles within a cube)."""
    state: Dict[Node, int] = {}
    path: List[Node] = []

    def visit(n: Node) -> None:
        state[n] = 1
        path.append(n)
        for d, shift in edges[n]:
            if shift is not None:
                continue
            if state.get(d) == 1:
                cycle = path[path.index(d):] + [d]
                whys, totals = [], []
                for a, b in zip(cycle, cycle[1:]):
                    found = explain(a, b)
                    if found:
                        whys.append(found[0])
                        totals += [found[1]] if found[1] else []
                raise RuleError(cycle_problem(cycle) + " " + " ".join(whys), suggestion=_fix_text(totals, links))
            if state.get(d) is None:
                visit(d)
        path.pop()
        state[n] = 2

    for n in nodes:
        if state.get(n) is None:
            visit(n)
    keys = {n: label(n) for n in nodes}
    back = {v: k for k, v in keys.items()}
    for group in _strong_groups([keys[n] for n in nodes], {keys[n]: [keys[d] for d, _ in es] for n, es in edges.items()}):
        members = {back[g] for g in group}
        shifts = {s for n in members for d, s in edges[n] if s is not None and d in members}
        if len(shifts) > 1:
            raise RuleError(shifts_problem(sorted(members, key=nodes.index)),
                            suggestion="Rules that read each other must do so along one dimension, one way: all with prev() or all with next() on it.")


def check_model_cycles(model: Model) -> None:
    """Rules of different cubes may not read each other round in a circle (as one cube's may
    not, _check_cycles): over every cube's rules, the cells each calculates and the cells each
    reference reads. Cycles within one cube were refused by _check_cycles."""
    g = ModelGraph(model)

    def label(n: Node) -> str:
        return f"{n[0]}: {n[1]}"

    def explain(a: Node, b: Node):
        ca, cb = g.cubes[a[0]], g.cubes[b[0]]
        ra = next(r for r in ca.rules if r.name == a[1])
        rb = next(r for r in cb.rules if r.name == b[1])
        found = _edge_why(ca, ra, g.regions[a[0]][a[1]], cb, rb, g.regions[b[0]][b[1]])
        return _why_text(cb, *found, label(a), label(b)) if found else None

    _refuse_cycles(g.nodes, g.edges, label,
                   lambda c: f"Rules in cubes {', '.join(sorted({n[0] for n in c}, key=str.lower))} form a cycle: {' -> '.join(label(x) for x in c)}.",
                   lambda ms: f"Rules in different cubes read each other along more than one dimension or direction: {', '.join(label(x) for x in ms)}.",
                   explain, False)


def link_source_region(link, link_cube: Cube, region: dict, source: Cube) -> dict:
    """The cells of the source cube a link cube's cells (region, by position there) are filled
    from: a pinned dimension at its pin, a dimension mapped by name at the same names, and any
    element where that cannot be told (an attribute map, a name or alias with no match, a summed
    dimension), so a loop is never missed."""
    pins = {normalise(k): v for k, v in link.pins.items()}
    by_source = {normalise(s.dimension): k for k, s in link.map.items() if s.attribute is None}
    lpos = {normalise(d.name): p for p, d in enumerate(link_cube.dims)}
    out: dict = {}
    for pos, dim in enumerate(source.dims):
        key = normalise(dim.name)
        if key in pins:
            eid = dim._by_name.get(normalise(pins[key]))
            if eid is not None:
                out[pos] = dim.descendants(eid)
        elif key in by_source and lpos.get(normalise(by_source[key])) in region and not any(
                k == "alias" for d in (link_cube.dims[lpos[normalise(by_source[key])]], dim) for k, _ in d.attribute_defs.values()):
            # (elements may match by alias, whose values are data a commit can change unchecked: then any element)
            lp = lpos[normalise(by_source[key])]
            ids = [dim._by_name.get(normalise(link_cube.dims[lp].elements[e].name)) for e in region[lp]]
            if all(i is not None for i in ids):
                out[pos] = frozenset().union(*(dim.descendants(i) for i in ids))
    return out


def check_models_cycles(models: Mapping[str, Model], graphs: Optional[Dict[str, ModelGraph]] = None) -> None:
    """Rules of different models may not read each other round in a circle through links (the
    server's check, at commit): each model's rule graph (ModelGraph), joined where a rule reads a
    link cube to the source's rules whose cells the link reads (link_source_region). Cycles
    within one model were refused when it compiled. graphs: ones already built, by model."""
    graphs = dict(graphs or {})
    for name, model in models.items():
        if name not in graphs:
            graphs[name] = ModelGraph(model)
    nodes: List[Node] = []
    edges: Dict[Node, List[Tuple[Node, Shift]]] = {}
    for name in models:
        g = graphs[name]
        for n in g.nodes:
            nodes.append((name,) + n)
            edges[(name,) + n] = [((name,) + d, s) for d, s in g.edges[n]]
    by_norm = {normalise(n): n for n in models}
    for name in models:
        g = graphs[name]
        links = {normalise(k): l for k, l in (getattr(models[name], "links", None) or {}).items()}
        for me, link_cube, region, shift in g.reads:
            link = links.get(normalise(link_cube.name))
            src = by_norm.get(normalise(link.model)) if link else None
            if src is None:
                continue
            try:
                source = models[src].cube(link.cube)
            except ModelError:
                continue
            sregion = link_source_region(link, link_cube, region, source)
            sshift = None
            if shift is not None:
                mapped = next((s for k, s in link.map.items() if normalise(k) == normalise(shift[0])), None)
                if mapped is not None and mapped.attribute is None:
                    sshift = (next((d.name for d in source.dims if normalise(d.name) == normalise(mapped.dimension)), mapped.dimension), shift[1])
            for other in graphs[src].rules_reading(source.name, sregion):
                edge = ((src,) + other, sshift)
                if edge not in edges[(name,) + me]:
                    edges[(name,) + me].append(edge)

    def label(n: Node) -> str:
        return f"{n[0]}::{n[1]}: {n[2]}"

    def explain(a: Node, b: Node):
        ga, gb = graphs[a[0]], graphs[b[0]]
        ca, cb = ga.cubes[a[1]], gb.cubes[b[1]]
        ra = next(r for r in ca.rules if r.name == a[2])
        rb = next(r for r in cb.rules if r.name == b[2])
        if a[0] == b[0]:
            found = _edge_why(ca, ra, ga.regions[a[1]][a[2]], cb, rb, gb.regions[b[1]][b[2]])
            return _why_text(cb, *found, label(a), label(b)) if found else None
        for k, l in (getattr(models[a[0]], "links", None) or {}).items():
            if by_norm.get(normalise(l.model)) != b[0] or normalise(l.cube) != normalise(cb.name):
                continue
            link_cube = models[a[0]].cubes[k]
            found = _edge_why(ca, ra, ga.regions[a[1]][a[2]], cb, rb, gb.regions[b[1]][b[2]], l, link_cube)
            if found:
                pins = {p: d._by_name.get(normalise(v)) for p, d in enumerate(cb.dims)
                        for k2, v in l.pins.items() if normalise(k2) == normalise(d.name) and d._by_name.get(normalise(v)) is not None}
                return _why_text(cb, *found, label(a), label(b), f" through link '{l.name}' from {b[0]}::{cb.name}", pins)
        return None

    _refuse_cycles(nodes, edges, label,
                   lambda c: f"Rules in models {', '.join(sorted({n[0] for n in c}, key=str.lower))} read each other through links in a cycle: {' -> '.join(label(x) for x in c)}.",
                   lambda ms: f"Rules in different models read each other through links along more than one dimension or direction: {', '.join(label(x) for x in ms)}.",
                   explain, True)


def compile_cube_rules(model: Model, cube: Cube) -> List[Rule]:
    rules: List[Rule] = []
    cube._rule_subsets = set()  # type: ignore[attr-defined]  # (dimension, subset) a rule target names, filled while compiling
    descriptions = getattr(cube, "rule_descriptions", None) or [None] * len(cube.rules_text)
    for text, description in zip(cube.rules_text, descriptions):
        rule = compile_rule(model, cube, text, description)
        if any(r.name == rule.name for r in rules):
            raise RuleError(f"Cube '{cube.name}' has two rules named '{rule.name}'.", suggestion="Give every rule a unique name.")
        rules.append(rule)
    _check_cycles(cube, rules)
    return rules
