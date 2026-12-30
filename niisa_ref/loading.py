# SPDX-License-Identifier: AGPL-3.0-only
"""Reading data files for load_data (stage plan 8a.6): files in the import folder, their rows
and the checks each row passes. The specification the Rust server's load (engine/src/load.rs)
follows, row for row.

A file is CSV or Parquet with one column per dimension of the cube (named as in the model, any
order, matched case-insensitively, extra columns ignored) and a value column named `value` or
`#value`. CSV: the separator is the most frequent of comma, semicolon and tab in the header
(comma on a tie); a byte order mark is ignored; quotes may hold separators, line breaks and
doubled quotes; blank lines are skipped. Parquet: every column is read as text.

Every row is checked as write_cells checks a cell: every element exists (names or aliases), the
cell is a leaf, no rule calculates it, and the value is a number with no more decimals than the
cell's type allows (or, with round, rounded half away from zero to them) that fits the type. An
empty or zero value clears the cell. Text cells take the field as written, untrimmed.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from typing import List, Optional, Tuple

from .model import MAX_TEXT_BYTES, MIN_STORE_SCALE, STORE_DIGITS, Coord, Cube, normalise

DATA_SUFFIXES = (".csv", ".parquet")
SEPARATORS = (",", ";", "\t")
SHOW = 5  # refused rows listed per reason
VALUE_COLUMNS = ("value", "#value")
_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)
# A number written with a decimal comma: points group the whole part's thousands (1.234.567,89).
_COMMA = re.compile(r"([+-]?)(\d{1,3}(?:\.\d{3})+|\d*)(?:,(\d*))?([eE][+-]?\d+)?", re.ASCII)

# Why a row was refused (the keys of refused_by_reason).
UNKNOWN = "unknown element in {}"
TOTAL = "targets a consolidated element"
RULE = "calculated by rule '{}'"
DECIMALS = "more decimals than its type allows"
TOO_LARGE = "too large for its type"
FLOAT = "float cell (rule results only)"
NOT_NUMBER = "not a number"
COLUMNS = "wrong number of columns"
TEXT_TOO_LONG = f"text over {MAX_TEXT_BYTES} bytes"
TEXT_ADD = "text cell (mode 'add' takes numbers)"
NOT_WRITABLE = "a cell you may not write"  # security step 2b


@dataclass
class Row:
    """A checked row: the cell, and its value (None clears), or why it was refused."""
    file: str
    number: int  # data row in its file, from 1 (the header and blank lines are not counted)
    values: List[str]
    coord: Optional[Coord] = None
    value: object = None  # Decimal at the cell's scale, text, or None
    refused: Optional[str] = None
    rounded: bool = False
    comma: Optional[str] = None  # the value, when refused as not a number but reads as one with a decimal comma


@dataclass
class Table:
    header: List[str]
    rows: List[List[str]] = field(default_factory=list)


# ----- CSV ------------------------------------------------------------------------------------
def csv_records(text: str) -> List[str]:
    """The records of a CSV text: lines, except that a line break inside quotes stays in its record."""
    out, start, quoted = [], 0, False
    for i, ch in enumerate(text):
        if ch == '"':
            quoted = not quoted
        elif ch == "\n" and not quoted:
            line = text[start:i]
            out.append(line[:-1] if line.endswith("\r") else line)
            start = i + 1
    if start < len(text):
        line = text[start:]
        out.append(line[:-1] if line.endswith("\r") else line)
    return out


def split_csv(line: str, sep: str) -> List[str]:
    """One CSV record's fields (quotes allowed; "" inside quotes is a quote)."""
    out, cur, quoted, i = [], [], False, 0
    while i < len(line):
        ch = line[i]
        if ch == '"' and quoted and i + 1 < len(line) and line[i + 1] == '"':
            cur.append('"')
            i += 1
        elif ch == '"':
            quoted = not quoted
        elif ch == sep and not quoted:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    out.append("".join(cur))
    return out


def separator(header: str) -> str:
    """The most frequent separator outside quotes in the header line; comma on a tie."""
    counts = {s: 0 for s in SEPARATORS}
    quoted = False
    for ch in header:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch in counts:
            counts[ch] += 1
    best = ","
    for s in SEPARATORS:
        if counts[s] > counts[best]:
            best = s
    return best


def read_csv(path: Path) -> Table:
    text = path.read_bytes().decode("utf-8")
    if text.startswith("﻿"):
        text = text[1:]
    records = csv_records(text)
    if not records:
        return Table([])
    sep = separator(records[0])
    return Table(split_csv(records[0], sep), [split_csv(r, sep) for r in records[1:] if r.strip()])


def read_parquet(path: Path) -> Table:
    import pyarrow as pa
    import pyarrow.parquet as pq
    table = pq.read_table(path)
    columns = [c.cast(pa.string()).to_pylist() for c in table.columns]
    rows = [["" if col[r] is None else col[r] for col in columns] for r in range(table.num_rows)]
    return Table(list(table.column_names), rows)


def read_table(path: Path) -> Table:
    return read_parquet(path) if path.suffix.lower() == ".parquet" else read_csv(path)


# ----- values ---------------------------------------------------------------------------------
def comma_to_point(raw: str) -> Optional[str]:
    """A number written with a decimal comma, rewritten with a decimal point (no grouping), or
    None when it is not written that way: '1.234,5' -> '1234.5'."""
    m = _COMMA.fullmatch(raw.strip())
    if not m:
        return None
    sign, whole, fraction, exponent = m.groups()
    return sign + whole.replace(".", "") + ("" if fraction is None else "." + fraction) + (exponent or "")


def looks_like_comma(raw: str) -> bool:
    """A value refused as not a number that reads as one with a decimal comma (the refusal suggests decimal ',')."""
    point = comma_to_point(raw) if "," in raw else None
    return point is not None and _NUMBER.fullmatch(point) is not None


def parse_number(raw: str, scale: int, round_: bool, comma: bool = False) -> Tuple[str, Optional[Decimal], bool]:
    """('ok', the value at `scale` or None when zero, rounded?) or (reason, None, False). With
    comma, the value is written with a decimal comma (and points grouping thousands)."""
    text = raw.strip()
    if comma:
        point = comma_to_point(text)
        if point is None:
            return NOT_NUMBER, None, False
        text = point
    if not _NUMBER.fullmatch(text):
        return NOT_NUMBER, None, False
    with localcontext() as ctx:
        ctx.prec, ctx.Emax, ctx.Emin = 100, 10**6, -10**6
        number = Decimal(text)
        if number == 0:
            return "ok", None, False
        if number.adjusted() >= STORE_DIGITS:
            return TOO_LARGE, None, False
        quantum = Decimal(1).scaleb(-scale)
        rounded = False
        if number.adjusted() < -scale - 1:  # every digit is below half the last place
            if not round_:
                return DECIMALS, None, False
            exact, rounded = Decimal(0).quantize(quantum), True
        else:
            exact = number.quantize(quantum, rounding=ROUND_HALF_UP)
            if exact != number:
                if not round_:
                    return DECIMALS, None, False
                rounded = True
        store = max(scale, MIN_STORE_SCALE)
        if abs(exact).scaleb(store) >= Decimal(10) ** STORE_DIGITS:
            return TOO_LARGE, None, False
        return "ok", (None if exact == 0 else exact), rounded


def check_row(cube: Cube, columns: List[int], vcol: int, fields: List[str], mode: str, round_: bool, row: Row, comma: bool = False,
              levels=None) -> Row:
    from .grants import cell_level, sees
    coord = []
    for p, dim in enumerate(cube.dims):
        name = fields[columns[p]]
        if not dim.has(name) or not sees(dim, dim.resolve(name).id):  # a hidden name is unknown (security step 1c)
            row.refused = UNKNOWN.format(dim.name)
            return row
        coord.append(dim.resolve(name).id)
    coord_t = tuple(coord)
    if not cube.is_leaf_coord(coord_t):
        row.refused = TOTAL
        return row
    if levels is not None and cell_level(levels, coord_t) < 2:
        row.refused = NOT_WRITABLE
        return row
    for rule in cube.rules:
        if rule.matches(coord_t, True):
            if rule.stet_ref is not None:
                break  # held under a rule that stets (4b.2c)
            row.refused = RULE.format(rule.name)
            return row
    row.coord = coord_t
    kind = cube.cell_type(coord_t)
    raw = fields[vcol]
    if kind.kind == "text":
        if mode == "add":
            row.refused = TEXT_ADD
        elif len(raw.encode("utf-8")) > MAX_TEXT_BYTES:
            row.refused = TEXT_TOO_LONG
        else:
            row.value = raw if raw != "" else None
        return row
    if raw.strip() == "":
        row.value = None
        return row
    if kind.kind == "float":
        row.refused = FLOAT
        return row
    status, value, rounded = parse_number(raw, kind.scale, round_, comma)
    if status != "ok":
        row.refused = status
        row.comma = raw if status == NOT_NUMBER and not comma and looks_like_comma(raw) else None
        return row
    row.value, row.rounded = value, rounded
    return row


def column_positions(cube: Cube, header: List[str]) -> Tuple[Optional[List[int]], Optional[int], Optional[str]]:
    """(dimension columns, value column, None) or (None, None, the problem)."""
    keys = [normalise(h) for h in header]
    columns = []
    for dim in cube.dims:
        if normalise(dim.name) not in keys:
            return None, None, f"has no column for dimension '{dim.name}'"
        columns.append(keys.index(normalise(dim.name)))
    for name in VALUE_COLUMNS:
        if name in keys:
            return columns, keys.index(name), None
    return None, None, "has no 'value' column"


def check_table(cube: Cube, name: str, table: Table, mode: str, round_: bool, comma: bool = False) -> List[Row]:
    columns, vcol, problem = column_positions(cube, table.header)
    if problem:
        raise ValueError(problem)
    from .grants import cube_levels
    levels = cube_levels(cube.dims, cube.name)
    out = []
    for i, fields in enumerate(table.rows, start=1):
        row = Row(name, i, fields)
        if len(fields) != len(table.header):
            row.refused = COLUMNS
            out.append(row)
            continue
        out.append(check_row(cube, columns, vcol, fields, mode, round_, row, comma, levels))  # type: ignore[arg-type]
    return out


# ----- the import folder ----------------------------------------------------------------------
def listing(folder: Path) -> List[str]:
    """What an agent may name: data files and folders directly in the import folder."""
    if not folder.is_dir():
        return []
    names = []
    for p in sorted(folder.iterdir(), key=lambda q: q.name):
        if p.is_dir():
            names.append(p.name + "/")
        elif p.suffix.lower() in DATA_SUFFIXES:
            names.append(p.name)
    return names


def files_in(folder: Path, name: str) -> List[Tuple[str, Path]]:
    """The data files a folder name stands for, in name order (not recursive)."""
    return [(f"{name.rstrip('/')}/{p.name}", p) for p in sorted(folder.iterdir(), key=lambda q: q.name)
            if p.is_file() and p.suffix.lower() in DATA_SUFFIXES]


def safe_name(name: str) -> bool:
    """A name inside the import folder: relative, with no '..' part."""
    if not name or name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", name) or "\\" in name:
        return False
    return ".." not in name.split("/")


def inside(folder: Path, path: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def import_folder(default: Optional[Path]) -> Optional[Path]:
    env = os.environ.get("NIISA_IMPORT_DIR")
    return Path(env) if env else default

