# SPDX-License-Identifier: AGPL-3.0-only
"""Rights rules (security step 4a, docs/data-driven-rights.md): a role's highest right on each cell
of a cube, given by one line of the rule language. They live in the model document, at the top:

    "rights": [{"role": "Planners", "cube": "Finance",
                "rule": "if(Status![Closed] = 1, \\"read\\", \\"write\\")"},
               {"role": "Planners", "cube": "Finance", "slice": {"Version": "Actual"}, "rule": "\\"read\\""}]

A rule gives a right by name, "none", "read" or "write"; an empty result (no branch applies) is
"write", so it lowers nothing there. It only lowers a right. slice limits it to part of the cube:
each named element and everything under it. deciders names the roles that may write the cells it
reads, besides model admins (step 4b).

A rights rule compiles as a rule of its cube with an empty target, whose results are the right
names turned into numbers: none 1, read 2, write 3, and 0 for an empty result. It varies over the
dimensions it depends on (its references follow the cell in them, its element tests and
attributes name them), and nothing else; at most MAX_COMBINATIONS of their elements."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, FrozenSet, List, Optional

from .errors import ModelError
from .model import closest, normalise

RIGHTS_KEYS = ("role", "cube", "slice", "rule", "deciders")
CODES = {"none": 1, "read": 2, "write": 3}
LEVEL_OF_CODE = {0: 2, 1: 0, 2: 1, 3: 2}  # a right's level (grants.py LEVEL) by its code; empty is write
MAX_COMBINATIONS = 1_000_000
EXAMPLE = 'Write "rights": [{"role": "Planners", "cube": "Finance", "rule": "if(Status![Closed] = 1, \\"read\\", \\"write\\")"}].'
RESULT_HELP = 'Give "none", "read" or "write", or if(<condition>, <right>, <right>).'


@dataclass
class RightsRule:
    role: str
    cube: str
    slice: Dict[int, FrozenSet[int]]  # position in the cube -> the elements it covers
    text: str
    rule: object  # rules.Rule
    depends: List[int]  # positions in the cube the rule varies over, in order
    deciders: List[str] = field(default_factory=list)
    slice_names: Dict[str, str] = field(default_factory=dict)  # as the document has them, names as the model has them


def _as_rights(text: Optional[str], what: str) -> Optional[str]:
    """A rule error's words for a rights rule: "Rights rule 2" for the rule's name."""
    if text is None:
        return None
    return text.replace("In rule 'rights',", f"In {what[0].lower()}{what[1:]},").replace("rule 'rights'", what[0].lower() + what[1:]) \
        .replace("Rule 'rights'", what)


def rights_results(node, what: str):
    """The expression with its results, the right names, as numbers; refuses any other result."""
    from .rules import Call, Num, RuleError, Text
    if isinstance(node, Text):
        code = CODES.get(node.value.strip().lower())
        if code is None:
            raise RuleError(f'{what} gives "{node.value}", which is not a right: none, read or write.', list(CODES), RESULT_HELP)
        return Num(Decimal(code))
    if isinstance(node, Call) and node.name == "if" and len(node.args) == 3:
        return Call("if", [node.args[0], rights_results(node.args[1], what), rights_results(node.args[2], what)])
    raise RuleError(f"{what} gives something that is not a right by name.", list(CODES), RESULT_HELP)


def depends_on(rule) -> List[int]:
    """The positions of the rule's cube its value can vary over: those its references leave to
    follow the cell, the cell's own element tested or read (an element as a value, parent())."""
    from .rules import Elem, Parent
    found = set()
    for ref in rule.refs:
        found.update(rp for _, rp in ref.shared)
        if ref.cube_name is None and not ref.held:  # this cube's own cell: every position it does not name follows the cell
            found.update(p for p in range(len(ref.cube.dims)) if p not in ref.overrides)
    seen = set()

    def walk(node) -> None:
        if id(node) in seen or node is None or isinstance(node, (str, int, float, bool, Decimal)):
            return
        seen.add(id(node))
        if isinstance(node, (Elem, Parent)) and node.pos is not None and getattr(node, "eid", None) is None:
            found.add(node.pos)
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
        elif isinstance(node, dict):
            for x in node.values():
                walk(x)
        elif hasattr(node, "__dataclass_fields__"):
            for name in node.__dataclass_fields__:
                if name not in ("cube", "of"):
                    walk(getattr(node, name))
    walk(rule.expr)
    for ref in rule.refs:
        walk(ref.lookup_nodes)
    return sorted(found)


def check_rights_rules(model, spec: object) -> List[RightsRule]:
    """The model's rights rules, checked and compiled."""
    from .rules import RuleError, compile_rights
    if spec is None:
        return []
    if not isinstance(spec, list):
        raise ModelError('The model document has "rights" that is not a list.', None, EXAMPLE)
    out: List[RightsRule] = []
    seen: Dict[tuple, int] = {}
    for i, r in enumerate(spec, 1):
        what = f"Rights rule {i}"
        if not isinstance(r, dict):
            raise ModelError(f"{what} is not an object.", list(RIGHTS_KEYS), EXAMPLE)
        for key in r:
            if key not in RIGHTS_KEYS:
                raise ModelError(f"{what} has an unknown key '{key}'.", closest(str(key), RIGHTS_KEYS) or list(RIGHTS_KEYS),
                                 "Fix the key's name, or leave it out.")
        role = r.get("role")
        if not isinstance(role, str) or not role.strip():
            raise ModelError(f"{what} has no role.", None, 'Give the name of a role of the server\'s access store, such as "role": "Planners".')
        role = " ".join(role.split())
        cname = r.get("cube")
        if not isinstance(cname, str) or not cname.strip():
            raise ModelError(f"{what} has no cube.", None, 'Give the cube whose cells it covers, such as "cube": "Finance".')
        live = [n for n, c in model.cubes.items() if c.kind == "model" and not c.deleted]
        cube = next((c for n, c in model.cubes.items() if normalise(n) == normalise(cname) and c.kind == "model" and not c.deleted), None)
        if cube is None:
            raise ModelError(f"{what} names cube '{cname}', which the model does not have.", closest(cname, live) or live[:10],
                             "Name one of the model's cubes.")
        text = r.get("rule")
        if not isinstance(text, str) or not text.strip():
            raise ModelError(f"{what} has no rule.", None, 'Give the right as a rule, such as "rule": "if(Status![Closed] = 1, \\"read\\", \\"write\\")".')
        text = " ".join(text.split())
        sl: Dict[int, FrozenSet[int]] = {}
        ids: Dict[int, int] = {}
        names: Dict[str, str] = {}
        given = r.get("slice")
        if given is not None:
            if not isinstance(given, dict):
                raise ModelError(f"{what} has a slice that is not an object.", None, 'Write "slice": {"Version": "Actual"}.')
            for dname, ename in given.items():
                pos = next((p for p, d in enumerate(cube.dims) if normalise(d.name) == normalise(str(dname))), None)
                if pos is None:
                    raise ModelError(f"{what} slices on '{dname}', which is not a dimension of cube '{cube.name}'.",
                                     closest(str(dname), [d.name for d in cube.dims]) or [d.name for d in cube.dims], "Name one of the cube's dimensions.")
                dim = cube.dims[pos]
                if pos in sl:
                    raise ModelError(f"{what} slices on '{dim.name}' twice.", None, "Name each dimension once.")
                if not isinstance(ename, str) or not dim.has(ename) or dim.resolve(ename).deleted:
                    shown = [e.name for e in dim.elements if not e.deleted]
                    raise ModelError(f"{what} slices on '{ename}', which is not an element of '{dim.name}'.",
                                     closest(str(ename), shown) or shown[:10], "Use one of the closest matches above, or search_elements to find the right name.")
                e = dim.resolve(ename)
                sl[pos] = dim.descendants(e.id)
                ids[pos] = e.id
                names[dim.name] = e.name
        deciders = r.get("deciders", [])
        if not isinstance(deciders, list) or not all(isinstance(d, str) and d.strip() for d in deciders):
            raise ModelError(f"{what} has deciders that is not a list of role names.", None, 'Write "deciders": ["Close managers"].')
        deciders = [" ".join(d.split()) for d in deciders]
        try:
            rule = compile_rights(model, cube, text, what)
        except RuleError as exc:
            raise ModelError(_as_rights(exc.problem, what), exc.valid_options, _as_rights(exc.suggestion, what)) from None
        depends = depends_on(rule)
        combos = 1
        for p in depends:
            combos *= sum(1 for e in cube.dims[p].elements if not e.deleted)
        if combos > MAX_COMBINATIONS:
            named = [cube.dims[p].name for p in depends]
            raise ModelError(f"{what} varies over {', '.join(named)}: {combos:,} combinations, more than {MAX_COMBINATIONS:,}.", named,
                             "Read fewer dimensions in the rule, for example a status by month and version rather than by product.")
        key = (normalise(role), normalise(cube.name), tuple(sorted(ids.items())))
        if key in seen:
            raise ModelError(f"Rights rules {seen[key]} and {i} give role '{role}' a rule on the same cells of cube '{cube.name}'.", None,
                             "Keep one rights rule for each role, cube and slice; combine them with if.")
        seen[key] = i
        out.append(RightsRule(role, cube.name, sl, text, rule, depends, deciders, names))
    return out
