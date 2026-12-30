# SPDX-License-Identifier: AGPL-3.0-only
"""Subsets (milestone 7c): saved, named queries over one dimension that return an ordered list
of elements, evaluated when used so they stay current as structure, attributes and data change.

A subset is declared in the model document under its dimension's "subsets", as stages that
apply in this order, each optional:

    hierarchy  {"below": E} or {"above": E}, "depth", "leaves" / "totals", "level", "hierarchy"
    text       {"regex": "^E0[1-3]$" or [...], "on": "name" | <alias or text attribute>}
    where      attribute conditions, exactly as read_slice's where
    data       {"cube": C, "cell": {...}, "top": N | "above": X | "below": X}
    picklist   {"elements": [...], "mode": "only" | "add_front" | "add_end"}
    sort       {"by": "definition" | "name" | "attribute" | "value", "descending": true, ...}

Every dimension also has standard subsets, generated, named with the system prefix '#_' that
model subsets cannot use: #_All, #_Leaves, #_Totals, '#_<root> tree' for each root, '#_Level n'
for each level (0 = leaves) and #_Default.

Regular expressions use the syntax both engines share: the Rust regex crate's, less what
Python's re cannot run, and nothing that only Python's re has. regex_to_python checks a pattern
against that syntax (refusing other features by name, with the same messages in both engines)
and gives the equivalent Python pattern.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation, localcontext
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Type

from .errors import ModelError, NiisaError, closest
from .model import SYSTEM_PREFIX, Dimension, Model, attribute_cube_name, default_name, is_system_name, normalise

WHERE_OPS = ["=", "!=", "in", "<", "<=", ">", ">=", "contains"]
STAGES = ["hierarchy", "text", "where", "data", "picklist", "sort"]
# Keys an agent may use for a fixed list of members, refused with the picklist form to use instead.
LIST_KEYS = ["elements", "members", "list"]
SUBSET_KEYS = ["description"] + STAGES + ["scope", "owner"]
SCOPES = ["shared", "private"]  # who sees a subset: everyone, or its owner (security step 5d)
# step 5d: a private subset saved by its owner is held under this key prefix, its owner and its name,
# so two owners' subsets of one name are apart and no shared name is ever such a key
PRIVATE_PREFIX = "#_private:"


def private_key(owner: str, name: str) -> str:
    return f"{PRIVATE_PREFIX}{owner}:{name}"


def private_key_ok(name: str, spec: object) -> bool:
    """Whether `name` is the key of a private subset with this definition (step 5d)."""
    owner = spec.get("owner") if isinstance(spec, Mapping) else None
    return (isinstance(spec, Mapping) and spec.get("scope") == "private" and isinstance(owner, str)
            and normalise(name).startswith(normalise(private_key(owner, ""))) and len(name) > len(private_key(owner, "")))


def subset_label(s: "Subset") -> str:
    """The name its owner knows a subset by: a private subset's key without its prefix and owner."""
    if s.scope == "private" and s.owner is not None and normalise(s.name).startswith(normalise(private_key(s.owner, ""))):
        return s.name[len(private_key(s.owner, "")):]
    return s.name
HIERARCHY_KEYS = ["below", "above", "depth", "leaves", "totals", "level", "hierarchy"]
TEXT_KEYS = ["regex", "on"]
DATA_KEYS = ["cube", "cell", "top", "above", "below"]
PICKLIST_KEYS = ["elements", "mode"]
PICKLIST_MODES = ["only", "add_front", "add_end"]
SORT_KEYS = ["by", "descending", "attribute", "cube", "cell"]
SORT_BY = ["definition", "name", "attribute", "value"]
MAX_PATTERN = 1000  # characters in one regular expression
MAX_PATTERNS = 20  # alternatives in one text stage
MAX_REPEAT = 1000  # the largest count in {n} or {n,m}


# ----- attribute conditions (shared with read_slice's where) ----------------------------------
def _attr_name(dim: Dimension, name: object) -> Optional[str]:
    matches = [a for a in dim.live_attributes() if normalise(a) == normalise(str(name))]
    return matches[0] if matches else None


def parse_where(dim: Dimension, spec: object, error: Type[NiisaError]) -> List[tuple]:
    """Attribute conditions as tests (attribute id, kind, op, targets), raising `error` on a
    bad condition. read_slice raises ApiError, a subset definition ModelError."""
    if not dim.live_attributes():
        raise error(f"Dimension '{dim.name}' has no attributes, so 'where' cannot select on it.", None,
                    "Declare attributes on the dimension, or drop 'where'.")
    if not isinstance(spec, Mapping):
        raise error(f"'where' must be an object of attribute to condition, not {spec!r}.", None,
                    'Give where like {"Region": "APAC"} or {"Headcount": {">": 10}}.')
    attrs = list(dim.attribute_defs)
    tests = []
    for name, cond in spec.items():
        attr = _attr_name(dim, name)
        if attr is None:
            raise error(f"Dimension '{dim.name}' has no attribute '{name}'.", attrs, "Use one of its attributes (listed).")
        kind = dim.attribute_defs[attr][0]
        op, target = ("=", cond) if not isinstance(cond, Mapping) else (next(iter(cond)) if len(cond) == 1 else None, None)
        if isinstance(cond, Mapping):
            if op not in WHERE_OPS:
                raise error(f"Condition {cond!r} on '{attr}' is not understood.", WHERE_OPS,
                            'Give a value for equality, or one operator such as {"!=": "APAC"}, {"in": ["APAC", "EMEA"]} or {">": 10}.')
            target = cond[op]
        if op in ("<", "<=", ">", ">=") and kind != "numeric":
            raise error(f"Attribute '{attr}' is {kind}, so it cannot be compared with '{op}'.", ["=", "!=", "in", "contains"],
                        "Compare text and alias attributes with =, !=, in or contains.")
        if op == "contains" and kind == "numeric":
            raise error(f"Attribute '{attr}' is numeric, so it cannot be compared with 'contains'.", ["=", "!=", "in", "<", "<=", ">", ">="],
                        "Compare numeric attributes with =, !=, in, <, <=, > or >=.")
        if op == "contains" and not (isinstance(target, str) and target.strip()):
            raise error(f"Condition 'contains' on '{attr}' needs some text, not {target!r}.", None, 'Give text such as {"contains": "fab"}.')
        if op == "in" and not isinstance(target, list):
            raise error(f"Condition 'in' on '{attr}' needs a list, not {target!r}.", None, 'Give a list such as {"in": ["APAC", "EMEA"]}.')
        targets = target if op == "in" else [target]
        if kind == "numeric":
            try:
                targets = [None if t is None or str(t).strip() == "" else Decimal(str(t)) for t in targets]
            except InvalidOperation:
                raise error(f"Condition value {target!r} for '{attr}' is not a number.", None, 'Give a number such as 10 or "2.5".') from None
        else:
            targets = [None if t is None or str(t) == "" else " ".join(str(t).split()).lower() for t in targets]
        tests.append((attrs.index(attr), kind, op, targets))
    return tests


def where_filter(dim: Dimension, tests: Sequence[tuple], ids: Sequence[int], value: Callable) -> List[int]:
    """The members whose attributes meet every test; value(cube, coord) reads a cell as the
    engine being read sees it (base or sandbox)."""
    cube = attribute_cube_name(dim.name)

    def meets(eid: int) -> bool:
        for aid, kind, op, targets in tests:
            v = value(cube, (eid, aid))
            if v is not None:
                v = Decimal(str(v)) if kind == "numeric" else " ".join(str(v).split()).lower()
            if op in ("=", "in"):
                ok = v in targets
            elif op == "!=":
                ok = v != targets[0]
            elif op == "contains":
                ok = v is not None and targets[0] in v
            else:
                t = targets[0]
                ok = v is not None and t is not None and {"<": v < t, "<=": v <= t, ">": v > t, ">=": v >= t}[op]
            if not ok:
                return False
        return True

    return [e for e in ids if meets(e)]


# ----- regular expressions: the shared syntax -------------------------------------------------
_META = set("\\.+*?()|[]{}^$#&-~")  # the characters that may be escaped (Rust's meta characters)
_CLASS_ESCAPES = set("dDwWsS")
_CHAR_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "f": "\f", "v": "\v", "a": "\a"}
_HEX = {"x": 2, "u": 4, "U": 8}
_ESCAPES_TEXT = r"\d \D \w \W \s \S \b \B \A \z \n \t \r \f \v \a \xHH \uHHHH \UHHHHHHHH"


def regex_to_python(pattern: str, where: str) -> str:
    """Check a pattern against the syntax both engines share and return the Python pattern
    that matches exactly what the Rust regex crate would (compiled with re.IGNORECASE, as
    Rust compiles it after '(?i)'). Raises ModelError naming the first unsupported feature."""

    def refuse(feature: str, suggestion: str) -> ModelError:
        return ModelError(f"The pattern '{pattern}' in {where} uses {feature}, which subsets do not support.", None, suggestion)

    if not isinstance(pattern, str):
        raise ModelError(f"A pattern in {where} is {pattern!r}, not text.", None, 'Give the pattern as a string, such as "^E0[1-3]$".')
    if len(pattern) > MAX_PATTERN:
        raise ModelError(f"A pattern in {where} is {len(pattern)} characters long, over the limit of {MAX_PATTERN}.", None,
                         "Shorten the pattern, or split it into several patterns (they are alternatives).")
    out: List[str] = []
    # One frame per open group: [active flags, flag specs opened bare in this group, closing text].
    frames: List[list] = [[frozenset("i"), [], ""]]
    names: set = set()
    can_repeat = False  # whether the last item is something a repetition can apply to
    after_repeat = False  # whether the last item is a repetition (so only a lazy '?' may follow)
    lazy = False  # whether that repetition already has its lazy '?'
    i, n = 0, len(pattern)

    def apply_flags(flags: frozenset, spec: str) -> frozenset:
        on, _, off = spec.partition("-")
        return (flags | set(on)) - set(off)

    def hex_escape(j: int, letter: str) -> int:
        """Check \\xHH, \\uHHHH or \\UHHHHHHHH starting at the letter; return the index after it."""
        digits = pattern[j + 1:j + 1 + _HEX[letter]]
        if pattern[j + 1:j + 2] == "{":
            raise refuse(f"the escape \\{letter}{{...}}", f"Write the character as \\x{'H' * 2}, \\u{'H' * 4} or \\U{'H' * 8}.")
        if len(digits) != _HEX[letter] or not all(c in "0123456789abcdefABCDEF" for c in digits):
            raise refuse(f"an incomplete escape \\{letter}", f"Give exactly {_HEX[letter]} hex digits after \\{letter}.")
        if int(digits, 16) > 0x10FFFF or 0xD800 <= int(digits, 16) <= 0xDFFF:
            raise refuse(f"the escape \\{letter}{digits}, which is not a Unicode character", "Give a Unicode scalar value.")
        return j + 1 + _HEX[letter]

    def escape_problem(c: str) -> ModelError:
        if c in "0123456789":  # ASCII only, so both engines read the same characters as digits
            return refuse("a backreference or octal escape", "Backreferences are not supported; match the text itself instead.")
        if c in "pP":
            return refuse("a Unicode class such as \\p{L}", "Use \\w, \\d, \\s or a character class such as [a-z].")
        if c == "k":
            return refuse("a named backreference", "Backreferences are not supported; match the text itself instead.")
        if c == "Z":
            return refuse("\\Z", "Use \\z for the end of the text, or $.")
        return refuse(f"the escape \\{c}", f"Escape only these punctuation characters: \\ . + * ? ( ) | [ ] {{ }} ^ $ # & - ~, "
                                           f"or use one of {_ESCAPES_TEXT}.")

    while i < n:
        c = pattern[i]
        frame = frames[-1]
        if c == "\\":
            if i + 1 >= n:
                raise refuse("a backslash at the end", "Escape a backslash as \\\\.")
            e = pattern[i + 1]
            if e in _META:
                out.append(pattern[i:i + 2])
                i += 2
                can_repeat, after_repeat = True, False
            elif e in _CLASS_ESCAPES or e in _CHAR_ESCAPES:
                out.append(pattern[i:i + 2])
                i += 2
                can_repeat, after_repeat = True, False
            elif e in _HEX:
                j = hex_escape(i + 1, e)
                out.append(pattern[i:j])
                i = j
                can_repeat, after_repeat = True, False
            elif e in "bBA":
                # Python's \B never matches empty text; Rust's does (no word characters, so no boundary).
                out.append("(?:\\B|\\A\\Z)" if e == "B" else pattern[i:i + 2])
                i += 2
                can_repeat, after_repeat = False, False
            elif e == "z":
                out.append("\\Z")
                i += 2
                can_repeat, after_repeat = False, False
            else:
                raise escape_problem(e)
        elif c == "[":
            i = _class(pattern, i, out, refuse, escape_problem, hex_escape)
            can_repeat, after_repeat = True, False
        elif c == "(":
            rest = pattern[i:]
            if rest.startswith("(?=") or rest.startswith("(?!"):
                raise refuse("lookahead", "Lookahead is not supported; use several patterns or a where stage instead.")
            if rest.startswith("(?<=") or rest.startswith("(?<!"):
                raise refuse("lookbehind", "Lookbehind is not supported; use several patterns or a where stage instead.")
            if rest.startswith("(?P="):
                raise refuse("a named backreference", "Backreferences are not supported; match the text itself instead.")
            if rest.startswith("(?#"):
                raise refuse("a comment group (?#...)", "Remove the comment.")
            if rest.startswith("(?("):
                raise refuse("a conditional group", "Use several patterns (they are alternatives) instead.")
            if rest.startswith("(?>"):
                raise refuse("an atomic group (?>...)", "Use an ordinary group (...) or (?:...).")
            if rest.startswith("(?<"):
                raise refuse("a named group (?<name>...)", "Name a group with (?P<name>...).")
            if rest.startswith("(?P<"):
                close = pattern.find(">", i + 4)
                name = pattern[i + 4:close] if close >= 0 else ""
                if close < 0 or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,31}", name):
                    raise refuse("a group name that is not a letter or _ followed by letters, digits or _",
                                 "Name a group like (?P<code>...).")
                if name in names:
                    raise refuse(f"the group name '{name}' twice", "Give each group its own name.")
                names.add(name)
                out.append(pattern[i:close + 1])
                frames.append([frame[0], [], ")"])
                i = close + 1
            elif rest.startswith("(?"):
                m = re.match(r"\(\?([A-Za-z]*)(?:-([A-Za-z]*))?([:)])", rest)
                if not m:
                    raise refuse("a group that starts '(?' but is not (?:...), (?P<name>...) or a flag group such as (?i) or (?-i:...)",
                                 "Write a literal ? after ( as \\?.")
                on, off, end = m.group(1), m.group(2) or "", m.group(3)
                spec = on + ("-" + off if m.group(2) is not None else "")
                for f in on + off:
                    if f not in "ims":
                        raise refuse(f"the flag '{f}'", "Use the flags i (case-insensitive), m (^ and $ at line ends) and s (. matches a new line).")
                letters = on + off
                if (not letters and end == ")") or (m.group(2) is not None and not off) or len(set(letters)) != len(letters):
                    raise refuse(f"the flag group '(?{spec}{end}'", "Give each flag once, such as (?i), (?-i) or (?m-s:...).")
                if end == ":":
                    out.append(f"(?{spec}:" if letters else "(?:")
                    frames.append([apply_flags(frame[0], spec), [], ")"])
                else:
                    # A bare flag group applies to the rest of the enclosing group, alternatives
                    # included (Rust). Python only scopes flags, so open a scoped group here.
                    out.append(f"(?{spec}:")
                    frame[1].append(spec)
                    frame[0] = apply_flags(frame[0], spec)
                    can_repeat, after_repeat = False, False
                    i += len(m.group(0))
                    continue
                i += len(m.group(0))
            else:
                out.append("(")
                frames.append([frame[0], [], ")"])
                i += 1
            can_repeat, after_repeat = False, False
        elif c == ")":
            if len(frames) == 1:
                raise refuse("a ) that closes no group", "Escape a literal ) as \\).")
            out.append(")" * len(frame[1]) + frame[2])
            frames.pop()
            i += 1
            can_repeat, after_repeat = True, False
        elif c == "|":
            out.append(")" * len(frame[1]) + "|" + "".join(f"(?{s}:" for s in frame[1]))
            i += 1
            can_repeat, after_repeat = False, False
        elif c in "*+?":
            if after_repeat:
                if c == "?" and not lazy:
                    out.append("?")
                    i += 1
                    lazy = True
                    continue
                if c == "+" and not lazy:
                    raise refuse("a possessive repetition such as a*+", "Use a greedy (a*) or lazy (a*?) repetition.")
                raise refuse("a repetition of a repetition", "Group the repeated part first, such as (?:a*)*, or escape the character.")
            if not can_repeat:
                raise refuse(f"a {c} with nothing to repeat", f"Escape a literal {c} as \\{c}.")
            out.append(c)
            i += 1
            can_repeat, after_repeat, lazy = False, True, False
        elif c == "{":
            m = re.match(r"\{([0-9]+)(,([0-9]*))?\}", pattern[i:])  # ASCII digits, as the Rust checker reads them
            if not m:
                raise refuse("a { that is not a repetition such as {2}, {2,} or {2,5}", "Escape a literal { as \\{.")
            if after_repeat:
                raise refuse("a repetition of a repetition", "Group the repeated part first, such as (?:a*)*, or escape the character.")
            if not can_repeat:
                raise refuse("a { with nothing to repeat", "Escape a literal { as \\{.")
            low = int(m.group(1))
            high = int(m.group(3)) if m.group(3) else None
            if max(low, high or 0) > MAX_REPEAT:
                raise refuse(f"a repetition count above {MAX_REPEAT}", f"Repeat at most {MAX_REPEAT} times.")
            if high is not None and high < low:
                raise refuse(f"the repetition {m.group(0)}, whose minimum is above its maximum", "Give the smaller count first.")
            out.append(m.group(0))
            i += len(m.group(0))
            can_repeat, after_repeat, lazy = False, True, False
        elif c in "]}":
            raise refuse(f"an unescaped {c}", f"Escape a literal {c} as \\{c}.")
        elif c == "^":
            out.append("^")
            i += 1
            can_repeat, after_repeat = False, False
        elif c == "$":
            # Rust's $ is the end of the text (or of a line, under m); Python's also matches
            # before a final new line, so use \Z outside m.
            out.append("$" if "m" in frame[0] else "\\Z")
            i += 1
            can_repeat, after_repeat = False, False
        else:
            out.append(c)
            i += 1
            can_repeat, after_repeat = True, False
    if len(frames) > 1:
        raise refuse("a group that is not closed", "Close every ( with a ).")
    out.append(")" * len(frames[0][1]))
    return "".join(out)


def _class(pattern: str, i: int, out: List[str], refuse, escape_problem, hex_escape) -> int:
    """Check the character class starting at pattern[i] == '[' and copy it; return the index after it."""
    start = i
    i += 1
    if pattern[i:i + 1] == "^":
        i += 1
    first = True
    prev: Optional[int] = None  # the code point of the last single character, for a range
    while True:
        if i >= len(pattern):
            raise refuse("a character class that is not closed", "Close every [ with a ], or escape a literal [ as \\[.")
        c = pattern[i]
        if c == "]" and not first:
            break
        first = False
        if c == "[":
            raise refuse("a [ inside a character class", "Escape it as \\[; nested classes and classes such as [:alpha:] are not supported.")
        if pattern[i:i + 2] in ("&&", "--", "~~"):
            raise refuse(f"'{pattern[i:i + 2]}' inside a character class", f"Escape the characters, such as \\{pattern[i]}\\{pattern[i]}.")
        if c == "-" and prev is not None and pattern[i + 1:i + 2] not in ("]", ""):
            lo = prev
            i += 1
            c2 = pattern[i]
            if c2 == "\\":
                if i + 1 >= len(pattern):
                    raise refuse("a backslash at the end", "Escape a backslash as \\\\.")
                e = pattern[i + 1]
                if e in _META:
                    hi, i = ord(e), i + 2
                elif e in _CHAR_ESCAPES:
                    hi, i = ord(_CHAR_ESCAPES[e]), i + 2
                elif e in _HEX:
                    j = hex_escape(i + 1, e)
                    hi, i = int(pattern[i + 2:j], 16), j
                elif e in _CLASS_ESCAPES:
                    raise refuse(f"a range that ends in \\{e}", "Ranges go between single characters, such as a-z.")
                else:
                    raise escape_problem(e)
            elif c2 == "[":
                raise refuse("a [ inside a character class", "Escape it as \\[; nested classes and classes such as [:alpha:] are not supported.")
            else:
                hi, i = ord(c2), i + 1
            if hi < lo:
                raise refuse(f"a range from {chr(lo)!r} down to {chr(hi)!r}", "Give the lower character first, such as a-z.")
            if pattern[i:i + 1] == "-" and pattern[i + 1:i + 2] not in ("]", ""):
                raise refuse("a - right after a range", "Escape a literal - as \\-, or put it last in the class.")
            prev = None
            continue
        if c == "\\":
            if i + 1 >= len(pattern):
                raise refuse("a backslash at the end", "Escape a backslash as \\\\.")
            e = pattern[i + 1]
            if e in _META:
                prev, i = ord(e), i + 2
            elif e in _CHAR_ESCAPES:
                prev, i = ord(_CHAR_ESCAPES[e]), i + 2
            elif e in _HEX:
                j = hex_escape(i + 1, e)
                prev, i = int(pattern[i + 2:j], 16), j
            elif e in _CLASS_ESCAPES:
                prev, i = None, i + 2
                if pattern[i:i + 1] == "-" and pattern[i + 1:i + 2] not in ("]", ""):
                    raise refuse(f"a range that starts at \\{e}", "Ranges go between single characters, such as a-z.")
            else:
                raise escape_problem(e)
            continue
        prev = ord(c)
        i += 1
    out.append(pattern[start:i + 1])
    return i + 1


# ----- definitions --------------------------------------------------------------------------
@dataclass
class Subset:
    """A subset of one dimension. `spec` is the definition as declared (or generated, for the
    standard subsets); the other fields are its checked, resolved form."""

    name: str
    dimension: str
    spec: dict
    standard: bool = False
    description: str = ""
    # hierarchy stage: (start, anchor id, depth, leaves, totals, level, hierarchy root id)
    hierarchy: Optional[tuple] = None
    text: Optional[Tuple[List[re.Pattern], Optional[int]]] = None  # (patterns, attribute id or None for the name)
    where: Optional[List[tuple]] = None
    data: Optional[tuple] = None  # (cube name, coord with the subset's position open, op, threshold or count)
    picklist: Optional[Tuple[List[int], str]] = None
    sort: Optional[tuple] = None  # (by, descending, attribute id, (cube name, coord) or None)
    scope: str = "shared"
    owner: Optional[str] = None


def _keys(spec: object, allowed: List[str], what: str, example: str) -> Mapping:
    if not isinstance(spec, Mapping):
        raise ModelError(f"The {what} is {spec!r}, not an object.", allowed, f"Write it like {example}.")
    for key in spec:
        if key not in allowed:
            raise ModelError(f"The {what} has an unknown key '{key}'.", closest(str(key), allowed) or allowed, f"Write it like {example}.")
    return spec


def _int(value: object, what: str, low: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        raise ModelError(f"The {what} is {value!r}, not a whole number of at least {low}.", None, f"Give a whole number such as {max(low, 1)}.")
    return value


def _flag(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise ModelError(f"The {what} is {value!r}, not true or false.", ["true", "false"], "Give true or false.")
    return value


def _element(dim: Dimension, name: object, what: str) -> int:
    if not isinstance(name, str) or not dim.has(name):
        shown = str(name)
        raise ModelError(f"The {what} names '{shown}', which is not an element of '{dim.name}'.",
                         closest(shown, [e.name for e in dim.elements]) or [e.name for e in dim.elements[:10]],
                         "Use one of the closest matches above, or search_elements to find the right name.")
    return dim.resolve(name).id


def _data_cell(model: Model, dim: Dimension, spec: Mapping, what: str) -> Tuple[str, tuple]:
    """The cube and the coordinate a data stage or value sort reads, with the subset's
    dimension left open (-1 at its position)."""
    if "cube" not in spec:
        raise ModelError(f"The {what} names no cube.", list(model.cubes), 'Give "cube" and "cell", such as {"cube": "Finance", "cell": {"Account": "Revenue"}}.')
    cube = None
    for cname, c in model.cubes.items():
        if normalise(cname) == normalise(str(spec["cube"])):
            cube = c
    if cube is None:
        raise ModelError(f"The {what} reads cube '{spec['cube']}', which does not exist.", closest(str(spec["cube"]), model.cubes) or list(model.cubes),
                         "Use one of the model's cubes.")
    if not any(d is dim for d in cube.dims):
        raise ModelError(f"The {what} reads cube '{cube.name}', which does not have dimension '{dim.name}'.",
                         [c.name for c in model.cubes.values() if any(d is dim for d in c.dims)],
                         f"Read a cube that has '{dim.name}', so each element has its own value.")
    pos = next(p for p, d in enumerate(cube.dims) if d is dim)
    cell = spec.get("cell", {})
    if not isinstance(cell, Mapping):
        raise ModelError(f"The cell of the {what} is {cell!r}, not an object of dimension to element.", [d.name for d in cube.dims],
                         'Give a cell like {"Account": "Revenue", "Time": "FY"}.')
    given: Dict[int, str] = {}
    for dname, ename in cell.items():
        key = normalise(str(dname))
        p = next((q for q, d in enumerate(cube.dims) if normalise(d.name) == key), None)
        if p is None:
            raise ModelError(f"The cell of the {what} names dimension '{dname}', which cube '{cube.name}' does not have.",
                             [d.name for d in cube.dims], "Use the cube's dimensions.")
        if p == pos:
            raise ModelError(f"The cell of the {what} fixes '{dim.name}', the subset's own dimension.", None,
                             f"Leave '{dim.name}' out of the cell: each element of the subset reads its own value.")
        given[p] = str(ename)
    coord = []
    for p, d in enumerate(cube.dims):
        if p == pos:
            coord.append(-1)
            continue
        name = given.get(p) or default_name(d)
        if name is None:
            raise ModelError(f"The cell of the {what} gives no element for '{d.name}', which has no single top element.",
                             [e.name for e in d.elements[:10]], f'Add "{d.name}": "<element>" to the cell.')
        coord.append(_element(d, name, f"cell of the {what}"))
    return cube.name, tuple(coord)


def define_subset(model: Model, dim: Dimension, name: str, spec: object, standard: bool = False) -> Subset:
    """Check a subset definition and resolve its names to element ids."""
    where = f"subset '{name}' of '{dim.name}'"
    if isinstance(spec, Mapping) and any(k in spec for k in LIST_KEYS):
        key = next(k for k in LIST_KEYS if k in spec)
        raise ModelError(f"The definition of {where} has an unknown key '{key}': a fixed list of members is a picklist stage.",
                         STAGES, 'Write it like {"picklist": {"elements": ["Jul-26", "Aug-26"], "mode": "only"}}.')
    spec = _keys(spec, SUBSET_KEYS, f"definition of {where}", '{"hierarchy": {"below": "Group", "leaves": true}}')
    s = Subset(name, dim.name, dict(spec), standard, str(spec.get("description", "")))
    s.scope = spec.get("scope", "shared")  # type: ignore[assignment]
    if s.scope not in SCOPES:
        raise ModelError(f"Subset '{name}' of '{dim.name}' has scope {s.scope!r}.", SCOPES,
                         "Use shared (everyone sees it) or private (only its owner does).")
    s.owner = spec.get("owner")  # type: ignore[assignment]
    if s.owner is not None and not isinstance(s.owner, str):
        raise ModelError(f"Subset '{name}' of '{dim.name}' has an owner that is not text.", None, "Write the owner as a JSON string, or leave it out.")

    if "hierarchy" in spec:
        what = f"hierarchy stage of {where}"
        h = _keys(spec["hierarchy"], HIERARCHY_KEYS, what, '{"below": "Group", "depth": 1}')
        if "below" in h and "above" in h:
            raise ModelError(f"The {what} gives both 'below' and 'above'.", ["below", "above"], "Give one of them.")
        tops = dim.view_hierarchies()
        root = None
        if "hierarchy" in h:
            hname = next((k for k in tops if normalise(k) == normalise(str(h["hierarchy"]))), None)
            if hname is None:
                raise ModelError(f"The {what} names hierarchy '{h['hierarchy']}', which '{dim.name}' does not have.", list(tops),
                                 "Use one of the dimension's hierarchies.")
            root = tops[hname]
        start, anchor = "all", None
        for key in ("below", "above"):
            if key in h:
                start, anchor = key, _element(dim, h[key], what)
                if root is not None and anchor not in dim.descendants(root):
                    raise ModelError(f"The {what} starts at '{dim.elements[anchor].name}', which is not in hierarchy '{h['hierarchy']}'.",
                                     None, "Start at an element of that hierarchy, or leave 'hierarchy' out.")
        if start == "all" and root is not None:
            start, anchor = "below", root
        depth = None
        if "depth" in h:
            depth = _int(h["depth"], f"depth in the {what}", 0)
            if start == "all":
                raise ModelError(f"The {what} gives a depth but no element to count it from.", ["below", "above", "hierarchy"],
                                 'Give "below" or "above" an element, or "hierarchy", with the depth.')
        leaves = _flag(h["leaves"], f"'leaves' in the {what}") if "leaves" in h else False
        totals = _flag(h["totals"], f"'totals' in the {what}") if "totals" in h else False
        if leaves and totals:
            raise ModelError(f"The {what} asks for leaves only and totals only.", ["leaves", "totals"], "Give one of them, or neither for both.")
        level = _int(h["level"], f"level in the {what}", 0) if "level" in h else None
        s.hierarchy = (start, anchor, depth, leaves, totals, level, root if start == "above" else None)

    if "text" in spec:
        what = f"text stage of {where}"
        t = _keys(spec["text"], TEXT_KEYS, what, '{"regex": "^E0[1-3]$", "on": "Code"}')
        if "regex" not in t:
            raise ModelError(f"The {what} gives no regex.", TEXT_KEYS, 'Give "regex", such as {"regex": "^AU"}.')
        patterns = t["regex"] if isinstance(t["regex"], list) else [t["regex"]]
        if not patterns or len(patterns) > MAX_PATTERNS:
            raise ModelError(f"The {what} gives {len(patterns)} patterns; give 1 to {MAX_PATTERNS}.", None,
                             "Combine patterns with | inside one pattern, or use a where stage.")
        compiled = [re.compile(regex_to_python(p, f"the {what}"), re.IGNORECASE) for p in patterns]
        on = t.get("on", "name")
        aid = None
        if normalise(str(on)) != "name":
            attr = _attr_name(dim, on)
            if attr is None:
                raise ModelError(f"The {what} matches on '{on}', which is neither 'name' nor an attribute of '{dim.name}'.",
                                 ["name"] + [a for a in dim.live_attributes() if dim.attribute_defs[a][0] != "numeric"],
                                 "Match on the element name, or on an alias or text attribute.")
            if dim.attribute_defs[attr][0] == "numeric":
                raise ModelError(f"The {what} matches on '{attr}', which is a numeric attribute.",
                                 ["name"] + [a for a in dim.live_attributes() if dim.attribute_defs[a][0] != "numeric"],
                                 "Match text on the name or an alias or text attribute; select numbers with a where stage.")
            aid = list(dim.attribute_defs).index(attr)
        s.text = (compiled, aid)

    if "where" in spec:
        s.where = parse_where(dim, spec["where"], ModelError)

    if "data" in spec:
        what = f"data stage of {where}"
        d = _keys(spec["data"], DATA_KEYS, what, '{"cube": "Finance", "cell": {"Account": "Revenue"}, "top": 10}')
        ops = [k for k in ("top", "above", "below") if k in d]
        if len(ops) != 1:
            raise ModelError(f"The {what} gives {'none' if not ops else ' and '.join(ops)} of top, above and below.", ["top", "above", "below"],
                             "Give exactly one: top N (largest first), or above or below a value.")
        cube, coord = _data_cell(model, dim, d, what)
        if ops[0] == "top":
            arg = _int(d["top"], f"top in the {what}", 1)
        else:
            try:
                if isinstance(d[ops[0]], bool):
                    raise InvalidOperation
                arg = Decimal(str(d[ops[0]]))
                if not arg.is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                raise ModelError(f"The value '{ops[0]}' in the {what} is {d[ops[0]]!r}, not a number.", None,
                                 'Give a number such as 1000 or "1000.50".') from None
        s.data = (cube, coord, ops[0], arg)

    if "picklist" in spec:
        what = f"picklist of {where}"
        p = _keys(spec["picklist"], PICKLIST_KEYS, what, '{"elements": ["AU01", "NZ01"], "mode": "only"}')
        elements = p.get("elements")
        if not isinstance(elements, list) or not elements:
            raise ModelError(f"The {what} gives no list of elements.", None, 'Give "elements", such as ["AU01", "NZ01"].')
        mode = p.get("mode", "only")
        if mode not in PICKLIST_MODES:
            raise ModelError(f"The {what} has mode {mode!r}.", PICKLIST_MODES,
                             "Use only (keep these, in this order), add_front or add_end (add them before or after the rest).")
        ids: List[int] = []
        for e in elements:
            eid = _element(dim, e, what)
            if eid in ids:
                raise ModelError(f"The {what} lists '{dim.elements[eid].name}' twice.", None, "List each element once.")
            ids.append(eid)
        s.picklist = (ids, mode)

    if "sort" in spec:
        what = f"sort of {where}"
        o = _keys(spec["sort"], SORT_KEYS, what, '{"by": "name", "descending": true}')
        by = o.get("by", "definition")
        if by not in SORT_BY:
            raise ModelError(f"The {what} sorts by {by!r}.", SORT_BY, "Sort by definition (the dimension's order), name, attribute or value.")
        allowed = {"definition": [], "name": [], "attribute": ["attribute"], "value": ["cube", "cell"]}[by]
        for key in ("attribute", "cube", "cell"):
            if key in o and key not in allowed:
                raise ModelError(f"The {what} sorts by {by}, which takes no '{key}'.", ["by", "descending"] + allowed,
                                 f"Remove '{key}', or sort by {'attribute' if key == 'attribute' else 'value'}.")
        descending = _flag(o["descending"], f"'descending' in the {what}") if "descending" in o else False
        aid, cell = None, None
        if by == "attribute":
            attr = _attr_name(dim, o.get("attribute", ""))
            if attr is None:
                raise ModelError(f"The {what} sorts by attribute '{o.get('attribute')}', which '{dim.name}' does not have.",
                                 dim.live_attributes(), 'Give "attribute" as one of the dimension\'s attributes.')
            aid = list(dim.attribute_defs).index(attr)
        if by == "value":
            cell = _data_cell(model, dim, o, what)
        s.sort = (by, descending, aid, cell)
    return s


def levels(dim: Dimension) -> Dict[int, int]:
    """Each element's level: 0 for a leaf, else one more than its highest child."""
    memo: Dict[int, int] = {}

    def level(eid: int) -> int:
        if eid not in memo:
            children = dim.elements[eid].children
            memo[eid] = 1 + max(level(c) for c, _ in children) if children else 0
        return memo[eid]

    for e in dim.elements:
        level(e.id)
    return memo


def standard_specs(dim: Dimension) -> Dict[str, dict]:
    """The standard subsets every dimension has, as definitions."""
    p = SYSTEM_PREFIX
    specs: Dict[str, dict] = {f"{p}All": {}, f"{p}Leaves": {"hierarchy": {"leaves": True}}, f"{p}Totals": {"hierarchy": {"totals": True}}}
    seen = set()
    for root in dim.view_hierarchies().values():
        if root not in seen:
            seen.add(root)
            specs[f"{p}{dim.elements[root].name} tree"] = {"hierarchy": {"below": dim.elements[root].name}}
    for n in range(max(levels(dim).values()) + 1):
        specs[f"{p}Level {n}"] = {"hierarchy": {"level": n}}
    default = default_name(dim)
    if default is not None:
        specs[f"{p}Default"] = {"picklist": {"elements": [default]}}
    return specs


def define_subsets(model: Model, dim: Dimension, specs: object) -> None:
    """The dimension's model subsets, checked, then its standard ones."""
    dim.subsets = {}
    for name, spec in standard_specs(dim).items():
        dim.subsets[name] = define_subset(model, dim, name, spec, standard=True)
    if not specs:
        return
    if not isinstance(specs, Mapping):
        raise ModelError(f"Dimension '{dim.name}' has 'subsets' that is not an object of subset name to definition.", None,
                         'Write "subsets": {"Reporting Entities": {"hierarchy": {"below": "Group", "leaves": true}}}.')
    for name, spec in specs.items():
        name = " ".join(str(name).split())
        if not name:
            raise ModelError(f"Dimension '{dim.name}' has a subset with an empty name.", None, "Give every subset a name.")
        if is_system_name(name) and not private_key_ok(name, spec):
            raise ModelError(f"Subset '{name}' of '{dim.name}' starts with '{SYSTEM_PREFIX}', which is reserved for the standard subsets.",
                             list(standard_specs(dim)), f"Choose a name that does not start with '{SYSTEM_PREFIX}'; the standard subsets are generated for you.")
        if any(normalise(n) == normalise(name) for n in dim.subsets):
            raise ModelError(f"Dimension '{dim.name}' defines subset '{name}' twice.", None, "Give each subset its own name.")
        dim.subsets[name] = define_subset(model, dim, name, spec)


def subset_json(s: Subset) -> dict:
    """A checked subset as the Rust server reads it from api.json: names resolved to element
    ids (positions), attributes to their index, patterns as written (the server compiles them
    with the regex crate), where as written (the server parses it as read_slice's)."""
    out: dict = {"name": s.name, "standard": s.standard, "description": s.description}
    if s.scope != "shared":
        out["scope"] = s.scope
    if s.owner is not None:
        out["owner"] = s.owner
    if not s.standard:  # the definition as written, which save_subset reports as what it replaced
        out["spec"] = s.spec
    if s.hierarchy is not None:
        start, anchor, depth, leaves, totals, level, root = s.hierarchy
        out["hierarchy"] = {"start": start, "element": anchor, "depth": depth, "leaves": leaves, "totals": totals,
                            "level": level, "root": root}
    if s.text is not None:
        regex = s.spec["text"]["regex"]
        out["text"] = {"patterns": regex if isinstance(regex, list) else [regex], "attribute": s.text[1]}
    if s.where is not None:
        out["where"] = s.spec["where"]
    if s.data is not None:
        cube, coord, op, arg = s.data
        out["data"] = {"cube": cube, "cell": list(coord), "op": op, "value": arg if op == "top" else str(arg)}
    if s.picklist is not None:
        out["picklist"] = {"elements": list(s.picklist[0]), "mode": s.picklist[1]}
    if s.sort is not None:
        by, descending, aid, cell = s.sort
        out["sort"] = {"by": by, "descending": descending, "attribute": aid,
                       "cube": None if cell is None else cell[0], "cell": None if cell is None else list(cell[1])}
    return out


def find_subset(dim: Dimension, name: object, error: Type[NiisaError], subsets: Optional[Mapping[str, Subset]] = None) -> Subset:
    """A subset by name: among `subsets` (a sandbox's or the base's, 8a), or the dimension's own."""
    pool = getattr(dim, "subsets", {}) if subsets is None else subsets
    for sname, s in pool.items():
        if normalise(sname) == normalise(str(name)):
            return s
    names = list(pool)
    raise error(f"Dimension '{dim.name}' has no subset '{name}'.", closest(str(name), names) or names,
                "Use one of its subsets (listed); describe_model lists every dimension's subsets.")


# ----- evaluation ---------------------------------------------------------------------------
def _number(v: object) -> Optional[Decimal]:
    """A cell value as a number, or None for empty or text."""
    if v is None or isinstance(v, str):
        return None
    return Decimal(str(v))


def members(dim: Dimension, subset: Subset, value: Callable) -> List[int]:
    """The subset's elements, in order. value(cube, coord) reads a cell as the engine being
    read sees it, so a sandbox's subsets follow its own attributes and data."""
    ids = _hierarchy(dim, subset.hierarchy)
    if subset.text is not None:
        patterns, aid = subset.text

        def text_of(eid: int) -> Optional[str]:
            if aid is None:
                return dim.elements[eid].name
            v = value(attribute_cube_name(dim.name), (eid, aid))
            return None if v is None else str(v)

        ids = [e for e in ids if _text_match(text_of(e), patterns)]
    if subset.where is not None:
        ids = where_filter(dim, subset.where, ids, value)
    if subset.data is not None:
        cube, coord, op, arg = subset.data
        scored = [(e, _number(value(cube, _at(coord, e)))) for e in ids]
        scored = [(e, v) for e, v in scored if v is not None]
        if op == "top":
            ids = [e for e, _ in sorted(scored, key=lambda x: x[1], reverse=True)[:arg]]
        elif op == "above":
            ids = [e for e, v in scored if v > arg]
        else:
            ids = [e for e, v in scored if v < arg]
    if subset.picklist is not None:
        picks, mode = subset.picklist
        present = set(ids)
        if mode == "only":
            ids = [e for e in picks if e in present]
        elif mode == "add_front":
            ids = picks + [e for e in ids if e not in set(picks)]
        else:
            ids = [e for e in ids if e not in set(picks)] + picks
    if subset.sort is not None:
        ids = _sort(dim, subset.sort, ids, value)
    return ids


def subset_kind(subset: Subset) -> dict:
    """How describe_model shows a saved subset: "fixed list" (a picklist of only its own members,
    perhaps sorted) or "dynamic" (worked out when used), the stages that define it, and what
    besides structure its members change with."""
    stages = [st for st in STAGES if getattr(subset, st) is not None]
    fixed = subset.picklist is not None and subset.picklist[1] == "only" and set(stages) <= {"picklist", "sort"}
    out: dict = {"kind": "fixed list" if fixed else "dynamic", "stages": stages}
    if changes_with(subset):
        out["changes_with"] = changes_with(subset)
    return out


def changes_with(subset: Subset) -> Optional[str]:
    """What a subset's members can change with, or None when only structure decides them (a
    hierarchy stage, patterns on names, a picklist; a sort changes only their order)."""
    if subset.where is not None or (subset.text is not None and subset.text[1] is not None):
        return "attribute values"
    if subset.data is not None:
        return "cell values"
    return None


def fixed_members(dim: Dimension, subset: Subset) -> List[int]:
    """The members of a subset that changes_with() says only structure decides, in definition order."""
    assert changes_with(subset) is None

    def no_value(cube: str, coord: tuple) -> object:
        raise AssertionError("a fixed subset reads no cells")

    return sorted(members(dim, replace(subset, sort=None), no_value))


def _text_match(text: Optional[str], patterns: List[re.Pattern]) -> bool:
    return text is not None and any(p.search(text) for p in patterns)


def _at(coord: tuple, eid: int) -> tuple:
    return tuple(eid if c == -1 else c for c in coord)


def _hierarchy(dim: Dimension, stage: Optional[tuple]) -> List[int]:
    if stage is None:
        return [e.id for e in dim.live()]
    start, anchor, depth, leaves, totals, level, root = stage
    if start == "all":
        ids = [e.id for e in dim.live()]
    elif start == "below":
        dist = _distances(anchor, lambda e: [c for c, _ in dim.elements[e].children])
        order: List[int] = []
        seen = set()

        def walk(eid: int) -> None:  # preorder, each element at its first appearance
            if eid in seen:
                return
            seen.add(eid)
            order.append(eid)
            for c, _ in dim.elements[eid].children:
                walk(c)

        walk(anchor)
        ids = [e for e in order if depth is None or dist[e] <= depth]
    else:
        allowed = dim.descendants(root) if root is not None else None
        dist = _distances(anchor, lambda e: [p for p, _ in dim.elements[e].parents if allowed is None or p in allowed])
        ids = [e for e in dist if depth is None or dist[e] <= depth]  # nearest first
    if leaves:
        ids = [e for e in ids if dim.is_leaf(e)]
    if totals:
        ids = [e for e in ids if not dim.is_leaf(e)]
    if level is not None:
        lv = levels(dim)
        ids = [e for e in ids if lv[e] == level]
    return ids


def _distances(start: int, step: Callable[[int], List[int]]) -> Dict[int, int]:
    """Breadth-first: each element reached from start, in the order reached, with its fewest steps."""
    dist = {start: 0}
    queue = [start]
    for eid in queue:
        for nxt in step(eid):
            if nxt not in dist:
                dist[nxt] = dist[eid] + 1
                queue.append(nxt)
    return dist


def _sort(dim: Dimension, stage: tuple, ids: List[int], value: Callable) -> List[int]:
    by, descending, aid, cell = stage
    if by == "definition":
        return sorted(ids, reverse=descending)
    if by == "name":
        return sorted(ids, key=lambda e: dim.elements[e].name.lower(), reverse=descending)
    if by == "attribute":
        kind = list(dim.attribute_defs.values())[aid][0]

        def key(e: int):
            v = value(attribute_cube_name(dim.name), (e, aid))
            if v is None:
                return None
            return Decimal(str(v)) if kind == "numeric" else str(v).lower()
    else:
        cube, coord = cell

        def key(e: int):
            return _number(value(cube, _at(coord, e)))

    keyed = [(e, key(e)) for e in ids]
    filled = sorted([x for x in keyed if x[1] is not None], key=lambda x: x[1], reverse=descending)
    return [e for e, _ in filled] + [e for e, k in keyed if k is None]  # empty values last either way
