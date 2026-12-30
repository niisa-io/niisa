# SPDX-License-Identifier: AGPL-3.0-only
"""Renames (stage plan 8b.1): names before and after a list of rename operations.

A rename keeps the id of what it renames: the ledger takes the new name at the same id, and
cells move between an old and a new structure by translating names through the renames instead
of matching them. The operations are, in order,
    {"op": "rename", "kind": "element" | "dimension" | "cube" | "attribute", "dimension"?, "from", "to"}
where "dimension" (for elements and attributes) names the dimension as it was at that step.

Generated names follow their source: renaming dimension D renames its attribute cube #_D and
attribute dimension #_D_; an attribute is an element of #_D_; renaming cube C renames the cube
#_input_C that holds inputs under its rules that stet (4b.2c)."""

from __future__ import annotations

from typing import Iterable, List, Optional, Tuple

from .model import normalise

INPUT = "#_input_"
Step = Tuple[str, Optional[str], str, str]  # kind, dimension, from, to


def _same(a: Optional[str], b: Optional[str]) -> bool:
    return a is not None and b is not None and normalise(a) == normalise(b)


def attribute_dimension(name: str) -> Optional[str]:
    """The dimension whose attributes `name` holds, for an attribute dimension #_D_."""
    return name[2:-1] if name.startswith("#_") and name.endswith("_") and len(name) > 3 else None


class Renames:
    def __init__(self, ops: Iterable[dict] = ()) -> None:
        self.steps: List[Step] = [(op["kind"], op.get("dimension"), op["from"], op["to"]) for op in ops if op.get("op") == "rename"]

    def __bool__(self) -> bool:
        return bool(self.steps)

    def then(self, other: "Renames") -> "Renames":
        out = Renames()
        out.steps = self.steps + other.steps
        return out

    def _order(self, back: bool) -> List[Step]:
        return [(k, d, b, a) for k, d, a, b in reversed(self.steps)] if back else self.steps

    # ----- one kind at a time; back=True undoes the renames (after -> before) -----------------

    def dimension(self, name: str, back: bool = False) -> str:
        inner = attribute_dimension(name)
        if inner is not None:
            return f"#_{self.dimension(inner, back)}_"
        for kind, _, a, b in self._order(back):
            if kind == "dimension" and _same(name, a):
                name = b
        return name

    def cube(self, name: str, back: bool = False) -> str:
        if name.startswith(INPUT):
            return INPUT + self.cube(name[len(INPUT):], back)
        if name.startswith("#_"):
            return "#_" + self.dimension(name[2:], back)  # an attribute cube #_D
        for kind, _, a, b in self._order(back):
            if kind == "cube" and _same(name, a):
                name = b
        return name

    def element(self, dim: str, name: str, back: bool = False) -> str:
        """An element of dimension `dim` (named as before these renames when back is False, as
        after them when back is True)."""
        owner = attribute_dimension(dim)
        want = "attribute" if owner is not None else "element"
        d = owner if owner is not None else dim
        for kind, sd, a, b in self._order(back):
            if kind == "dimension" and _same(d, a):
                d = b
            elif kind == want and _same(sd, d) and _same(name, a):
                name = b
        return name

    def attribute(self, dim: str, name: str, back: bool = False) -> str:
        return self.element(f"#_{dim}_", name, back)

    def ledger(self, ledger: dict) -> dict:
        """A ledger (names in id order) with the names these renames give."""
        if not self.steps:
            return ledger
        return {"dimensions": [{"name": self.dimension(d["name"]), "elements": [self.element(d["name"], e) for e in d["elements"]]}
                               for d in ledger.get("dimensions", [])],
                "cubes": [self.cube(c) for c in ledger.get("cubes", [])]}


NONE = Renames()


def renames_of(model) -> Renames:
    """The renames a model's names carry from the server's first structure (Api._renamed)."""
    return getattr(model, "renames", NONE)


class Translate:
    """Names in model `old` as model `new` has them: back through old's renames, forward through
    new's (both count from the same first structure)."""

    def __init__(self, old, new) -> None:
        before, after = renames_of(old), renames_of(new)
        # The renames both share (the history before the two models parted) cancel out: only the
        # ones after are followed (a cube made later under a renamed cube's old name, Dec 4).
        k = 0
        while k < min(len(before.steps), len(after.steps)) and before.steps[k] == after.steps[k]:
            k += 1
        self.old, self.new = Renames(), Renames()  # copies: the models' own renames stay as they are
        self.old.steps, self.new.steps = before.steps[k:], after.steps[k:]
        self.none = not self.old and not self.new

    def dimension(self, name: str) -> str:
        return name if self.none else self.new.dimension(self.old.dimension(name, back=True))

    def cube(self, name: str) -> str:
        return name if self.none else self.new.cube(self.old.cube(name, back=True))

    def element(self, dim: str, name: str) -> str:
        if self.none:
            return name
        first = self.old.dimension(dim, back=True)
        return self.new.element(first, self.old.element(dim, name, back=True))


# ----- the model document after a rename (everything but rule texts, which rename_rules does) ----

def _renamed_key(d: dict, old: str, new: str) -> dict:
    """The dict with key `old` (normalised) renamed to `new`, in place of it."""
    return {(new if normalise(k) == normalise(old) else k): v for k, v in d.items()}


def _outline_line(line: str, old: str, new: str) -> str:
    from .structure import outline_name
    name = outline_name(line)
    if normalise(name) != normalise(old):
        return line
    text = line.rstrip()
    return text[:len(text) - len(name)] + new


def _cell_keys(cell: object, op: dict) -> object:
    """A cell {dimension: element} after the rename."""
    if not isinstance(cell, dict):
        return cell
    kind, old, new = op["kind"], op["from"], op["to"]
    if kind == "dimension":
        return _renamed_key(cell, old, new)
    if kind == "element":
        return {k: (new if _same(k, op["dimension"]) and isinstance(v, str) and _same(v, old) else v) for k, v in cell.items()}
    return cell


def _subset(spec: object, dim_name: str, op: dict) -> object:
    """A subset definition of dimension `dim_name` after the rename."""
    if not isinstance(spec, dict):
        return spec
    kind, old, new = op["kind"], op["from"], op["to"]
    out = dict(spec)
    own_element = kind == "element" and _same(op["dimension"], dim_name)
    own_attribute = kind == "attribute" and _same(op["dimension"], dim_name)
    h = out.get("hierarchy")
    if isinstance(h, dict) and own_element:
        out["hierarchy"] = {k: (new if k in ("below", "above") and isinstance(v, str) and _same(v, old) else v) for k, v in h.items()}
    t = out.get("text")
    if isinstance(t, dict) and own_attribute and isinstance(t.get("on"), str) and _same(t["on"], old):
        out["text"] = {**t, "on": new}
    w = out.get("where")
    if isinstance(w, dict) and own_attribute:
        out["where"] = _renamed_key(w, old, new)
    for stage in ("data", "sort"):
        s = out.get(stage)
        if not isinstance(s, dict):
            continue
        s = dict(s)
        if kind == "cube" and isinstance(s.get("cube"), str) and _same(s["cube"], old):
            s["cube"] = new
        if "cell" in s:
            s["cell"] = _cell_keys(s["cell"], op)
        if stage == "sort" and own_attribute and isinstance(s.get("attribute"), str) and _same(s["attribute"], old):
            s["attribute"] = new
        out[stage] = s
    p = out.get("picklist")
    if isinstance(p, dict) and own_element and isinstance(p.get("elements"), list):
        out["picklist"] = {**p, "elements": [new if isinstance(e, str) and _same(e, old) else e for e in p["elements"]]}
    return out


def rename_document(doc: dict, op: dict) -> None:
    """Apply a rename to a model document, in place: the thing renamed and every place that names
    it, except rule texts (rename_rules) and other models' links (the hub does those)."""
    kind, old, new = op["kind"], op["from"], op["to"]
    dims = doc.get("dimensions") or []
    cubes = doc.get("cubes") or []
    if kind == "dimension":
        for d in dims:
            if _same(d.get("name"), old):
                d["name"] = new
        for c in cubes:
            c["dimensions"] = [new if _same(x, old) else x for x in c.get("dimensions", [])]
            if "type_dimensions" in c:
                c["type_dimensions"] = [new if _same(x, old) else x for x in c["type_dimensions"]]
            if isinstance(c.get("order"), list):
                c["order"] = [new if _same(x, old) else x for x in c["order"]]
            if isinstance(c.get("added_at"), dict):
                c["added_at"] = _renamed_key(c["added_at"], old, new)
            if isinstance(c.get("removed_at"), dict):
                c["removed_at"] = _renamed_key(c["removed_at"], old, new)
        for link in doc.get("links") or []:
            if isinstance(link.get("map"), dict):
                link["map"] = _renamed_key(link["map"], old, new)
    elif kind == "cube":
        for c in cubes:
            if _same(c.get("name"), old):
                c["name"] = new
        for link in doc.get("links") or []:
            if _same(link.get("name"), old):
                link["name"] = new
    elif kind in ("element", "attribute"):
        d = next((x for x in dims if _same(x.get("name"), op["dimension"])), None)
        if d is not None and kind == "element":
            for h, lines in (d.get("hierarchies") or {}).items():
                d["hierarchies"][h] = [_outline_line(line, old, new) for line in lines]
            cons = d.get("consolidations")
            if isinstance(cons, dict):
                d["consolidations"] = {(new if _same(k, old) else k): [
                    ([new, x[1]] if isinstance(x, list) and x and _same(x[0], old) else new if isinstance(x, str) and _same(x, old) else x)
                    for x in v] for k, v in cons.items()}
            els = d.get("elements")
            if isinstance(els, list):
                d["elements"] = [new if isinstance(e, str) and _same(e, old) else e for e in els]
            elif isinstance(els, dict):
                d["elements"] = _renamed_key(els, old, new)
            if isinstance(d.get("default"), str) and _same(d["default"], old):
                d["default"] = new
            if isinstance(d.get("closed_through"), str) and _same(d["closed_through"], old):
                d["closed_through"] = new
            if isinstance(d.get("deleted_elements"), list):  # Dec 5: a deleted element gives up its name
                d["deleted_elements"] = [new if isinstance(e, str) and _same(e, old) else e for e in d["deleted_elements"]]
            for g in d.get("grants") or [] if isinstance(d.get("grants"), list) else []:  # security step 1a
                if isinstance(g, dict) and isinstance(g.get("element"), str) and _same(g["element"], old):
                    g["element"] = new
            for c in doc.get("cubes") or []:  # Dec 6: where a cube put its cells when this dimension was added
                at = c.get("added_at")
                if isinstance(at, dict):
                    c["added_at"] = {k: (new if _same(k, d.get("name")) and isinstance(v, str) and _same(v, old) else v) for k, v in at.items()}
                gone = c.get("removed_at")  # Dec 7: where it kept them when this dimension was removed
                if isinstance(gone, dict):
                    c["removed_at"] = {k: (new if _same(k, d.get("name")) and isinstance(v, str) and _same(v, old) else v) for k, v in gone.items()}
        if d is not None and kind == "attribute":
            if isinstance(d.get("attributes"), dict):
                d["attributes"] = _renamed_key(d["attributes"], old, new)
            for meta in (d.get("elements") or {}).values() if isinstance(d.get("elements"), dict) else []:
                if isinstance(meta, dict) and isinstance(meta.get("attributes"), dict):
                    meta["attributes"] = _renamed_key(meta["attributes"], old, new)
            if isinstance(d.get("display_alias"), str) and _same(d["display_alias"], old):
                d["display_alias"] = new
            for g in d.get("grants") or [] if isinstance(d.get("grants"), list) else []:  # security step 5a: an attribute's grants follow it
                if isinstance(g, dict) and isinstance(g.get("attribute"), str) and _same(g["attribute"], old):
                    g["attribute"] = new
    # security step 4a: a rights rule names its cube, and its slice names dimensions and elements
    for r in doc.get("rights") or [] if isinstance(doc.get("rights"), list) else []:
        if not isinstance(r, dict):
            continue
        if kind == "cube" and _same(r.get("cube"), old):
            r["cube"] = new
        sl = r.get("slice")
        if isinstance(sl, dict):
            if kind == "dimension":
                r["slice"] = _renamed_key(sl, old, new)
            elif kind == "element":
                r["slice"] = {k: (new if _same(k, op["dimension"]) and isinstance(v, str) and _same(v, old) else v) for k, v in sl.items()}
    # subsets of every dimension can name the thing renamed (data stages name cubes and cells)
    for x in dims:
        if isinstance(x.get("subsets"), dict):
            x["subsets"] = {k: _subset(v, x["name"], op) for k, v in x["subsets"].items()}


# ----- rule texts: rewritten where the parser resolves each name, the rest kept as written ------

_FUNCS = ("attr", "parent", "prev", "next")


class _RuleRewrite:
    """The edits a rename makes to one rule's text, found as the parser reads it (rules.py:
    _tokenize, _split_lookups, _lists_out, _group_items), against the model before the rename."""

    def __init__(self, text: str, cube, model, op: dict, fmt: int) -> None:
        self.s, self.cube, self.model, self.op, self.fmt = text, cube, model, op, fmt
        self.r = Renames([op])
        self.edits: List[Tuple[int, int, str]] = []

    def edit(self, a: int, b: int, new: str) -> None:
        if normalise(self.s[a:b]) != normalise(new):
            self.edits.append((a, b, new))

    def result(self) -> str:
        out = self.s
        for a, b, new in sorted(self.edits, reverse=True):
            out = out[:a] + new + out[b:]
        return out

    def _cube(self, name: str):
        return next((c for n, c in self.model.cubes.items() if normalise(n) == normalise(name)), None)

    def scan(self, a: int, b: int) -> None:
        """An expression's text: references, Cube![...], attr/parent/prev/next arguments."""
        from .rules import KEYWORDS, _CUBE_REF, _IDENT, _close
        s, i = self.s, a
        while i < b:
            ch = s[i]
            if ch == '"':
                end = s.find('"', i + 1)
                i = b if end < 0 else end + 1
                continue
            if ch == "[":
                end = _close(s, i, self.fmt)
                if end < 0:
                    return
                self.ref(i + 1, end, self.cube)
                i = end + 1
                continue
            word_start = ch.isalpha() or ch in "_#"
            if word_start and (i == a or not (s[i - 1].isalnum() or s[i - 1] == "_")):
                m = _CUBE_REF.match(s, i)
                if m and m.end() <= b:
                    words = m.group(1).split()
                    if len(words) > 1 and words[0].lower() in KEYWORDS:
                        i += len(words[0])
                        continue
                    start = s.find("[", m.end())
                    end = _close(s, start, self.fmt) if start >= 0 else -1
                    if end < 0:
                        return
                    name = " ".join(words)
                    self.edit(m.start(1), m.end(1), self.r.cube(name))
                    self.ref(start + 1, end, self._cube(name))
                    i = end + 1
                    continue
                ident = _IDENT.match(s, i)
                if ident is None:
                    i += 1
                    continue
                j = ident.end()
                while j < b and s[j].isspace():
                    j += 1
                if ident.group().lower() in _FUNCS and j < b and s[j] == "(":
                    i = self.call(ident.group().lower(), j + 1, b)
                    continue
                i = ident.end()
                continue
            i += 1

    def call(self, fn: str, i: int, b: int) -> int:
        """attr(Dim, "Attribute"), parent(Dim), prev(Dim[, n]), next(Dim[, n]): the dimension's
        words (and the attribute's name); returns where scanning goes on."""
        from .rules import _IDENT
        s = self.s
        while i < b and s[i].isspace():
            i += 1
        first, last = i, i
        while True:
            m = _IDENT.match(s, i)
            if not m:
                break
            last = i = m.end()
            while i < b and s[i] == " ":
                i += 1
            if i >= b or not (s[i].isalpha() or s[i] == "_"):
                break
        if last == first:
            return i
        dim = s[first:last]
        self.edit(first, last, self.r.dimension(dim))
        if fn == "attr":
            q = s.find('"', last)
            close = s.find('"', q + 1) if q >= 0 else -1
            if q >= 0 and close > q and s[last:q].strip() == ",":
                op = self.op
                if op["kind"] == "attribute" and _same(op["dimension"], dim) and _same(s[q + 1:close], op["from"]):
                    self.edits.append((q + 1, close, op["to"]))
                return close + 1
        return last

    def ref(self, a: int, b: int, cube) -> None:
        """A reference's items [a:b] in cube `cube`: lookups (scanned as expressions in the rule's
        cube), element lists, then items grouped against the cube's names."""
        from .rules import _LOOKUP_START, _lookup_end
        s = self.s
        masked = list(s[a:b])
        i = a
        while i < b:  # lookups after a dimension's colon
            if s[i] == ":" and _LOOKUP_START.match(s, i + 1):
                end = _lookup_end(s, i + 1)
                if 0 <= end <= b:
                    self.scan(i + 1, end)
                    for k in range(i + 1, end):
                        masked[k - a] = "\x00"
                    i = end
                    continue
            i += 1
        lists: List[Tuple[int, int]] = []
        text = "".join(masked)
        subsets = {normalise(n) for d in (cube.dims if cube is not None else []) for n in d.subsets}
        k = 0
        while k < len(text):
            if text[k] == "{":
                end = text.find("}", k)
                if end > 0 and "," in text[k + 1:end] and normalise(text[k + 1:end]) not in subsets:
                    lists.append((a + k + 1, a + end))
                    for x in range(k, end + 1):
                        masked[x] = "\x01"
                    k = end + 1
                    continue
            k += 1
        if cube is None:
            return
        self.items(a, "".join(masked), cube, lists)

    def items(self, a: int, text: str, cube, lists: List[Tuple[int, int]]) -> None:
        from .rules import _names, _subset_item
        dims = {normalise(d.name): d for d in cube.dims}
        bounds, start = [], 0
        for k, ch in enumerate(text + ","):
            if ch == ",":
                bounds.append((start, k))
                start = k + 1
        n = 0
        while n < len(bounds):
            for m in range(len(bounds), n, -1):
                lo, hi = bounds[n][0], bounds[m - 1][1]
                hit = self.reading(text, lo, hi, dims, cube, _names, _subset_item)
                if hit is not None:
                    self.item(a, hit, cube, lists)
                    n = m
                    break
            else:
                lo, hi = bounds[n]
                colon = text.find(":", lo, hi)
                if colon >= 0 and "\x01" in text[colon:hi]:  # Dim:{a, b} element list
                    d = dims.get(normalise(text[lo:colon].strip()))
                    self.dim_qualifier(a, text, lo, colon)
                    for la, lb in lists:
                        if a + colon < la < a + hi and d is not None:
                            self.list_names(la, lb, d)
                elif colon >= 0:
                    self.dim_qualifier(a, text, lo, colon)
                n += 1

    @staticmethod
    def reading(text, lo, hi, dims, cube, names, subset_item):
        """The first reading of text[lo:hi] that names something: (dim span or None, name span)."""
        seg = text[lo:hi]
        for ci, ch in enumerate(seg):
            if ch == ":" and normalise(seg[:ci]) in dims:
                item = subset_item(seg[:ci].strip(), seg[ci + 1:].strip())
                if names(cube, item):
                    return (lo, lo + ci), (lo + ci + 1, hi), item
        item = subset_item(None, seg.strip())
        return (None, (lo, hi), item) if names(cube, item) else None

    def dim_qualifier(self, a: int, text: str, lo: int, colon: int) -> None:
        raw = text[lo:colon]
        x = a + lo + (len(raw) - len(raw.lstrip()))
        y = a + colon - (len(raw) - len(raw.rstrip()))
        self.edit(x, y, self.r.dimension(self.s[x:y]))

    def element_name(self, x: int, y: int, dim) -> None:
        op, written = self.op, self.s[x:y]
        if op["kind"] == "element" and _same(dim.name, op["dimension"]) and _same(written, op["from"]):
            self.edits.append((x, y, op["to"]))
        elif op["kind"] == "attribute" and _same(dim.name, f"#_{op['dimension']}_") and _same(written, op["from"]):
            self.edits.append((x, y, op["to"]))

    def list_names(self, la: int, lb: int, dim) -> None:
        pos = la
        for piece in self.s[la:lb].split(","):
            x = pos + (len(piece) - len(piece.lstrip()))
            y = pos + len(piece.rstrip())
            self.element_name(x, y, dim)
            pos += len(piece) + 1

    def item(self, a: int, hit, cube, lists) -> None:
        dspan, (nlo, nhi), (dim_text, name, is_subset) = hit
        if dspan is not None:
            raw = self.s[a + dspan[0]:a + dspan[1]]
            x = a + dspan[0] + (len(raw) - len(raw.lstrip()))
            y = a + dspan[1] - (len(raw) - len(raw.rstrip()))
            self.edit(x, y, self.r.dimension(self.s[x:y]))
        if is_subset or name.startswith("\x00"):
            return
        dims = [d for d in cube.dims if dim_text is None or normalise(d.name) == normalise(dim_text)]
        d = next((x for x in dims if x.has(name)), None)
        if d is None:
            return
        raw = self.s[a + nlo:a + nhi]
        x = a + nlo + (len(raw) - len(raw.lstrip()))
        y = a + nhi - (len(raw) - len(raw.rstrip()))
        self.element_name(x, y, d)


class _PinRewrite(_RuleRewrite):
    """restructure_cube add (Dec 6): every reference another cube's rule makes to `target` gets
    the added dimension pinned, ", Dim:Element" before its closing bracket. A reference must name
    the dimensions its cube does not share (else the rule is refused), and one that shares it
    would follow the cell and read another value; pinned, it reads what it read before."""

    def __init__(self, text: str, cube, model, target, qualifier: str, fmt: int) -> None:
        super().__init__(text, cube, model, {"op": "pin", "kind": "pin"}, fmt)
        self.target, self.qualifier = target, qualifier

    def ref(self, a: int, b: int, cube) -> None:
        if cube is not None and cube is self.target and cube is not self.cube:
            self.edits.append((b, b, self.qualifier))
        super().ref(a, b, cube)


def pin_rule(text: str, cube_name: str, model, target: str, dimension: str, element: str, fmt: int = 1) -> str:
    """A rule's text with its references to cube `target` pinned at `dimension`:`element`."""
    cube = next((c for n, c in model.cubes.items() if normalise(n) == normalise(cube_name)), None)
    tgt = next((c for n, c in model.cubes.items() if normalise(n) == normalise(target)), None)
    if tgt is None or cube is None or cube is tgt:
        return text
    rw = _PinRewrite(text, cube, model, tgt, f", {dimension}:{element}", fmt)
    rw.scan(0, len(text))
    return rw.result()


class _UnpinRewrite(_RuleRewrite):
    """restructure_cube remove (Dec 7): every item of a reference to `targets` (the cube and its
    companion) that names an element of the removed dimension is taken out with its comma,
    "Dim:Kept" or "Kept"; one naming another element is listed in `others` (the caller refuses
    the rule: compile_rule tells which cells it reads, this tells where the text says it)."""

    def __init__(self, text: str, cube, model, targets, dim, keep: str, fmt: int) -> None:
        super().__init__(text, cube, model, {"op": "unpin", "kind": "unpin"}, fmt)
        self.targets, self.dim, self.keep = targets, dim, keep
        self.others: List[str] = []
        # Dec 8: in the cube's own rules, a reference to another cube that has the dimension and
        # does not name it follows the cell's element of it, which every cell left has at keep:
        # it gets "Dim:keep" pinned, so it reads what it read. Open references: [cube, names it].
        self.pin_others = any(cube is t for t in targets)
        self.open: List[list] = []

    def _pins(self, cube) -> bool:
        return self.pin_others and cube is not None and not any(cube is t for t in self.targets) and any(d is self.dim for d in cube.dims)

    def ref(self, a: int, b: int, cube) -> None:
        self.open.append([cube, False])
        super().ref(a, b, cube)
        _, named = self.open.pop()
        if self._pins(cube) and not named:
            self.edits.append((b, b, f"{', ' if self.s[a:b].strip() else ''}{self.dim.name}:{self.keep}"))

    def dim_qualifier(self, a: int, text: str, lo: int, colon: int) -> None:
        if self.open and normalise(text[lo:colon].strip()) == normalise(self.dim.name):
            self.open[-1][1] = True
        super().dim_qualifier(a, text, lo, colon)

    def item(self, a: int, hit, cube, lists) -> None:
        dspan, (nlo, nhi), (dim_text, name, is_subset) = hit
        if self.open and self._pins(cube):
            if dim_text is not None and normalise(dim_text) == normalise(self.dim.name):
                self.open[-1][1] = True
            elif dim_text is None and not name.startswith("\x00"):
                d = next((x for x in cube.dims if (x.has(name) if not is_subset else normalise(name) in {normalise(n) for n in x.subsets})), None)
                if d is self.dim:
                    self.open[-1][1] = True
            return
        if cube is None or not any(cube is t for t in self.targets) or is_subset or name.startswith("\x00"):
            return
        dims = [d for d in cube.dims if dim_text is None or normalise(d.name) == normalise(dim_text)]
        d = next((x for x in dims if x.has(name)), None)
        if d is None or d is not self.dim:
            return
        if normalise(name) != normalise(self.keep):
            self.others.append(name)
            return
        start = a + (dspan[0] if dspan is not None else nlo)
        end = a + nhi
        while start < end and self.s[start].isspace():
            start += 1
        while end > start and self.s[end - 1].isspace():
            end -= 1
        s, j = self.s, end
        while j < len(s) and s[j] == " ":
            j += 1
        if j < len(s) and s[j] == ",":
            j += 1
            while j < len(s) and s[j] == " ":
                j += 1
            self.edits.append((start, j, ""))
            return
        i = start
        while i > 0 and s[i - 1] == " ":
            i -= 1
        if i > 0 and s[i - 1] == ",":
            self.edits.append((i - 1, end, ""))
            return
        self.edits.append((start, end, ""))


def unpin_rule(text: str, cube_name: str, model, target: str, dimension: str, keep: str, fmt: int = 1) -> Tuple[str, List[str]]:
    """A rule's text with the items naming `dimension`:`keep` taken out of its references to cube
    `target` (and its companion), and the other elements of `dimension` such references name. In
    `target`'s own rules, references to other cubes that follow `dimension` get it pinned at `keep`."""
    cube = next((c for n, c in model.cubes.items() if normalise(n) == normalise(cube_name)), None)
    tgt = next((c for n, c in model.cubes.items() if normalise(n) == normalise(target)), None)
    dim = next((d for n, d in model.dimensions.items() if normalise(n) == normalise(dimension)), None)
    if tgt is None or cube is None or dim is None:
        return text, []
    targets = [tgt] + [c for c in model.cubes.values() if c.kind == "input" and c.of is not None and normalise(c.of) == normalise(tgt.name)]
    rw = _UnpinRewrite(text, cube, model, targets, dim, keep, fmt)
    rw.scan(0, len(text))
    return rw.result(), rw.others


def rename_rule(text: str, cube_name: str, model, op: dict, fmt: int = 1) -> str:
    """A rule's text after a rename: only the names it renames change, as written elsewhere."""
    cube = next((c for n, c in model.cubes.items() if normalise(n) == normalise(cube_name)), None)
    rw = _RuleRewrite(text, cube, model, op, fmt)
    rw.scan(0, len(text))
    return rw.result()


# ----- other models' links follow a committed rename (8b.1) ---------------------------------------

def _source_of(v: object) -> Tuple[Optional[str], Optional[str]]:
    if isinstance(v, str):
        return v, None
    if isinstance(v, dict):
        return v.get("dimension"), v.get("attribute")
    return None, None


def link_reads(link: dict, op: dict) -> bool:
    """Does a link declaration (in another model) read what the rename renames in its source?"""
    kind, old, dim = op["kind"], op["from"], op.get("dimension")
    pins = link.get("pins") if isinstance(link.get("pins"), dict) else {}
    srcs = [_source_of(v) for v in (link.get("map") or {}).values()] if isinstance(link.get("map"), dict) else []
    if kind == "cube":
        return isinstance(link.get("cube"), str) and _same(link["cube"], old)
    if kind == "dimension":
        return any(d is not None and _same(d, old) for d, _ in srcs) or any(_same(k, old) for k in pins)
    if kind == "element":
        return any(_same(k, dim) and isinstance(v, str) and _same(v, old) for k, v in pins.items())
    if kind == "attribute":
        return any(d is not None and a is not None and _same(d, dim) and _same(a, old) for d, a in srcs)
    return False


def relink_declaration(link: dict, op: dict) -> None:
    """A link declaration after its source renamed something it reads (in place)."""
    kind, old, new, dim = op["kind"], op["from"], op["to"], op.get("dimension")
    if kind == "cube" and _same(link.get("cube"), old):
        link["cube"] = new
    if isinstance(link.get("map"), dict):
        out = {}
        for k, v in link["map"].items():
            d, a = _source_of(v)
            if kind == "dimension" and d is not None and _same(d, old):
                v = new if isinstance(v, str) else {**v, "dimension": new}
            elif kind == "attribute" and isinstance(v, dict) and d is not None and a is not None and _same(d, dim) and _same(a, old):
                v = {**v, "attribute": new}
            out[k] = v
        link["map"] = out
    if isinstance(link.get("pins"), dict):
        if kind == "dimension":
            link["pins"] = _renamed_key(link["pins"], old, new)
        elif kind == "element":
            link["pins"] = {k: (new if _same(k, dim) and isinstance(v, str) and _same(v, old) else v) for k, v in link["pins"].items()}


def relink_ops(links: object, source: str, renames: List[dict]) -> List[dict]:
    """The operations that make a model's links read what `renames`, committed in model
    `source`, renamed: {"op": "relink", "link", "kind", "dimension"?, "from", "to"}, in order."""
    import copy as _copy
    out = []
    for link in _copy.deepcopy(links) if isinstance(links, list) else []:
        if not isinstance(link, dict) or not isinstance(link.get("model"), str) or not _same(link["model"], source):
            continue
        for op in renames:
            if link_reads(link, op):
                out.append({"op": "relink", "link": link.get("name"), "kind": op["kind"],
                            **({"dimension": op["dimension"]} if op.get("dimension") else {}), "from": op["from"], "to": op["to"]})
                relink_declaration(link, op)
    return out


def relink_document(doc: dict, op: dict) -> None:
    for link in doc.get("links") or []:
        if isinstance(link, dict) and _same(link.get("name"), op["link"]):
            relink_declaration(link, op)
