# SPDX-License-Identifier: AGPL-3.0-only
"""niisa export: the cells of a view, against the Python reference read cell by cell.

On the hand-built graph model (fractional weights, shared and multi-parent elements, leaf and
all-level rules, float ratios), every cell of each view is read from the reference; the export
must contain exactly the non-empty ones the include list asks for, with equal values and the
right source (input, rule or total)."""

from __future__ import annotations

import csv
import itertools
import json
import subprocess
from decimal import Decimal

import pytest

from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (fixture)
from test_rust_server import hand_built_model_dir

VIEWS = [
    {"dimensions": {"Account": {"descendants": "EBITDA"}, "Time": {"descendants": "Measures"}, "Department": {"children": "Everything"},
                    "Entity": {"descendants": "Group"}, "Currency": {"leaves": "*"}, "Measure": {"elements": ["Local Amt", "Reporting Amt"]}}},
    {"dimensions": {"Account": {"elements": ["Margin %", "Revenue", "Sales", "FX Translated"]}, "Time": {"elements": ["Avg", "Thirds", "Jan"]},
                    "Entity": {"descendants": "Half Group"}, "Measure": "Reporting Amt"}},
    {"dimensions": {"Account": {"leaves": "*"}, "Department": {"leaves": "*"}, "Time": {"leaves": "*"}, "Currency": {"leaves": "*"},
                    "Entity": {"leaves": "*"}, "Measure": {"leaves": "*"}}, "include": ["inputs"]},
    {"dimensions": {"Account": {"descendants": "EBITDA"}, "Department": {"descendants": "All Functions"}, "Measure": {"leaves": "*"}},
     "include": ["rules", "totals"]},
]


def expand(api, cube, spec):
    """The reference's element lists for a view, as niisa export defines them."""
    out = []
    for dim in cube.dims:
        s = next((v for k, v in spec.get("dimensions", {}).items() if k.lower() == dim.name.lower()), None)
        if s is None:
            out.append([api._default(dim)])
        elif isinstance(s, str):
            out.append([s])
        elif "elements" in s:
            out.append(s["elements"])
        elif "leaves" in s:
            out.append([dim.elements[x].name for x in sorted(dim.leaf_ids if s["leaves"] == "*" else dim.leaf_set_under(dim.resolve(s["leaves"]).id))])
        elif "children" in s:
            out.append([dim.elements[c].name for c, _ in dim.resolve(s["children"]).children])
        else:
            seen, order, stack = set(), [], [dim.resolve(s["descendants"]).id]
            while stack:
                x = stack.pop()
                if x in seen:
                    continue
                seen.add(x)
                order.append(dim.elements[x].name)
                stack.extend(c for c, _ in reversed(dim.elements[x].children))
            out.append(order)
    return out


@pytest.mark.parametrize("view_no", range(len(VIEWS)))
def test_export_matches_reference(binary, tmp_path, view_no):
    model_dir = hand_built_model_dir(tmp_path / "m", "fixed(3)", graph=True)
    model, data = load_model_dir(model_dir)
    api = Api(model, data)
    engine_dir = export_dir(model_dir)
    spec = {"cube": "Finance", **VIEWS[view_no]}
    (tmp_path / "view.json").write_text(json.dumps(spec))
    out = tmp_path / "out.csv"
    subprocess.run([str(binary), "export", str(engine_dir), str(tmp_path / "view.json"), str(out)], check=True, capture_output=True)
    with open(out) as f:
        rows = list(csv.DictReader(f))
    cube = model.cube("Finance")
    names = [d.name for d in cube.dims]
    got = {tuple(r[n] for n in names): (r["value"], r["source"]) for r in rows}
    include = set(spec.get("include", ["inputs", "rules", "totals"]))
    expected = {}
    cells = list(itertools.product(*expand(api, cube, spec)))
    for start in range(0, len(cells), 500):
        batch = [dict(zip(names, c)) for c in cells[start:start + 500]]
        for c, r in zip(cells[start:start + 500], api.read_cells("Finance", batch)["cells"]):
            if r["value"] is None:
                continue
            coord = cube.coord(dict(zip(names, c)))
            leaf = cube.is_leaf_coord(coord)
            rule = any(x.matches(coord, leaf) for x in cube.rules)
            source = ("rule" if rule else "input") if leaf else ("rule" if rule else "total")
            if source == "input" and "inputs" not in include or source == "total" and "totals" not in include \
                    or source == "rule" and ("rules" not in include or not leaf and "totals" not in include):
                continue
            expected[c] = (r["value"], source)
    assert set(got) == set(expected), (sorted(set(expected) - set(got))[:5], sorted(set(got) - set(expected))[:5])
    for c, (value, source) in expected.items():
        gv, gs = got[c]
        assert gs == source, (c, gs, source)
        if isinstance(value, float):
            assert abs(float(gv) - value) <= 1e-9 * max(1, abs(value)), (c, gv, value)
        else:
            assert Decimal(gv) == Decimal(value), (c, gv, value)
    assert len(expected) > 10, len(expected)  # not vacuous
