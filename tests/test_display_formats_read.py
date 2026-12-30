# SPDX-License-Identifier: AGPL-3.0-only
"""Display formats, build step 2 (docs/display-formats.md): read_cells and read_slice with
`formatted: true` give each value's display text in the cell's format and a locale's separators
and date form; describe_model lists each element's format, the cube's default_format and the
dimensions whose formats a cube does not use. Values stay exact. Both engines alike."""

from __future__ import annotations

from decimal import Decimal

import pytest

from niisa_ref.formats import LOCALES, display, display_date
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir  # the payroll model
from test_rust_server import check_parity

CASES = [
    # value, format, type scale (None: float), locale, shown
    (Decimal("15687500.75"), "#,##0", 2, "en-US", "15,687,501"),
    (Decimal("0.4106"), "0.0%", 4, "en-US", "41.1%"),
    (Decimal("0.4106"), "0.0%", 4, "de-DE", "41,1%"),
    (Decimal("1234.5"), "0", 2, "en-US", "1235"),
    (Decimal("1234.5"), "0.00", 2, "en-US", "1234.50"),
    (Decimal("1234.5"), "#,##0.00", 2, "fr-FR", "1\u202f234,50"),
    (Decimal("1234567.891"), "#,##0.00", 4, "de-CH", "1'234'567.89"),
    (Decimal("1234.5"), "$#,##0", 2, "en-AU", "$1,235"),
    (Decimal("-1234.5"), "$#,##0", 2, "en-US", "-$1,235"),
    (Decimal("1234.5"), '#,##0 "FTE"', 2, "en-GB", "1,235 FTE"),
    (Decimal("-1234.5"), "#,##0;(#,##0)", 2, "en-US", "(1,235)"),
    (Decimal("-0.4"), "#,##0;(#,##0)", 2, "en-US", "0"),         # rounds to zero: unsigned, the positive part
    (Decimal("-0.4"), "0", 2, "en-US", "0"),
    (Decimal("999.995"), "#,##0.00", 3, "en-US", "1,000.00"),    # half away from zero, carried
    (Decimal("2.5"), "0", 2, "en-US", "3"),
    (Decimal("-2.5"), "0", 2, "en-US", "-3"),
    (Decimal("5"), '"a;b" 0', 0, "en-US", "a;b 5"),
    (Decimal("1234.5"), None, 2, "en-US", "1,234.50"),           # the default: the type's places, grouped
    (Decimal("-1234.5"), None, 0, "de-DE", "-1.235"),
    (1 / 3, None, None, "en-US", "0.333333"),                    # float: up to 6 places, zeros dropped
    (2.5, None, None, "de-DE", "2,5"),
    (1e-7, None, None, "en-US", "0"),
    (1e21, "#,##0", None, "en-US", "1,000,000,000,000,000,000,000"),
]


@pytest.mark.parametrize("value, fmt, scale, locale, shown", CASES)
def test_display(value, fmt, scale, locale, shown):
    """The same cases as engine/src/formats.rs's display tests."""
    assert display(value, fmt, scale, locale) == shown


def test_dates():
    assert [display_date("2026-03-04", loc) for loc in LOCALES] == ["04/03/2026", "03/04/2026", "04/03/2026", "04.03.2026", "04/03/2026", "04.03.2026"]
    assert display_date("4 March", "de-DE") == "4 March"


CELL = {"Version": "Budget", "Month": "Jul-26", "Cost Centre": "CC1"}


def cells(*pairs):
    return [{**CELL, "Employee": e, "Payroll Measure": m} for e, m in pairs]


GRID = cells(("E1", "FTE"), ("E1", "Gross Salary"), ("Team A", "Gross Salary"), ("All Employees", "FTE"), ("E2", "FTE"))


def read(locale=None, sandbox=None, **more):
    return ("read_cells", {"cube": "Payroll", "cells": GRID, "formatted": True, **({"locale": locale} if locale else {}),
                           **({"sandbox": sandbox} if sandbox else {}), **more})


def calls():
    meta = lambda **a: ("set_metadata", {"sandbox": "sb1", **a})  # noqa: E731
    rows = {"dimension": "Employee", "parent": "All Employees"}
    return [
        read(),                                                                       # no formats yet: the types' defaults
        ("create_sandbox", {"name": "f"}),
        meta(cube="Payroll", type_dimensions=["Payroll Measure"]),
        meta(dimension="Payroll Measure", element="FTE", format="#,##0.0"),
        meta(dimension="Payroll Measure", element="Gross Salary", format="$#,##0;($#,##0)"),
        meta(cube="Payroll", default_format="#,##0.00"),
        ("write_cells", {"sandbox": "sb1", "cube": "Payroll", "cells": [{"cell": cells(("E2", "FTE"))[0], "value": "-1234.5"}]}),
        ("add_attribute", {"sandbox": "sb1", "dimension": "Employee", "name": "Start", "kind": "date"}),
        ("write_cells", {"sandbox": "sb1", "cube": "#_Employee", "cells": [{"cell": {"Employee": "E1", "#_Employee_": "Start"}, "value": "2026-03-04"}]}),
        ("commit_sandbox", {"sandbox": "sb1"}),
        read(), read("de-DE"), read("fr-FR"), read("de-CH"), read("en-AU"), read("en-GB"),
        ("read_cells", {"cube": "Payroll", "cells": GRID}),                            # no text without formatted
        ("read_cells", {"cube": "Payroll", "cells": GRID, "formatted": False}),
        ("read_cells", {"cube": "Payroll", "cells": GRID, "locale": "de-DE"}),          # refused: locale without formatted
        read("xx-YY"),                                                                # refused: not a locale niisa shows
        ("read_cells", {"cube": "Payroll", "cells": GRID, "formatted": "yes"}),        # refused: not true or false
        ("read_cells", {"cube": "#_Employee", "formatted": True, "locale": "en-US",
                        "cells": [{"Employee": e, "#_Employee_": a} for e in ("E1", "E2") for a in ("Start", "Monthly Salary")]}),
        ("read_slice", {"cube": "Payroll", "rows": rows, "filter": {**CELL, "Payroll Measure": "Gross Salary"}, "formatted": True}),
        ("read_slice", {"cube": "Payroll", "rows": rows, "columns": {"dimension": "Payroll Measure"}, "filter": CELL,
                        "formatted": True, "locale": "de-DE", "include_empty": True}),
        ("read_slice", {"cube": "Payroll", "rows": rows, "filter": {**CELL, "Payroll Measure": "FTE"}, "compare_with": {"Version": "Actual"},
                        "formatted": True, "locale": "fr-FR"}),
        ("read_slice", {"cube": "Payroll", "rows": rows, "filter": {**CELL, "Payroll Measure": "FTE"}, "compare_with": {"Version": "Actual"}}),
        ("read_slice", {"cube": "Payroll", "rows": rows, "filter": CELL, "locale": "de-DE"}),   # refused
        ("describe_model", {"cube": "Payroll"}),
        ("create_sandbox", {"name": "g"}),
        ("set_metadata", {"sandbox": "sb2", "cube": "Payroll", "type_dimensions": []}),          # Payroll Measure's formats now unused
        ("describe_model", {"cube": "Payroll", "sandbox": "sb2"}),
        read(sandbox="sb2"),
    ]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), calls(), guard=False)


def test_reference_answers(tmp_path):
    from niisa_ref.api import Api, ApiError
    from niisa_ref.data import load_model_dir
    a = Api(*load_model_dir(model_dir(tmp_path / "m")))
    texts = lambda r: [c.get("text") for c in r["cells"]]  # noqa: E731
    assert texts(a.read_cells("Payroll", GRID, formatted=True)) == ["1.00", "8,000.00", "14,000.00", "3.00", "1.00"]
    s = a.create_sandbox("f")["sandbox"]
    a.set_metadata(sandbox=s, cube="Payroll", type_dimensions=["Payroll Measure"])
    a.set_metadata(sandbox=s, dimension="Payroll Measure", element="FTE", format="#,##0.0")
    a.set_metadata(sandbox=s, dimension="Payroll Measure", element="Gross Salary", format="$#,##0;($#,##0)")
    a.write_cells(sandbox=s, cube="Payroll", cells=[{"cell": cells(("E2", "FTE"))[0], "value": "-1234.5"}])
    a.commit_sandbox(s)
    assert texts(a.read_cells("Payroll", GRID, formatted=True)) == ["1.0", "$8,000", "($7,399,000)", "-1,232.5", "-1,234.5"]
    assert texts(a.read_cells("Payroll", GRID, formatted=True, locale="de-DE")) == ["1,0", "$8.000", "($7.399.000)", "-1.232,5", "-1.234,5"]
    assert [c["value"] for c in a.read_cells("Payroll", GRID, formatted=True)["cells"]] == [c["value"] for c in a.read_cells("Payroll", GRID)["cells"]]
    assert all("text" not in c for c in a.read_cells("Payroll", GRID)["cells"])
    with pytest.raises(ApiError, match="locale goes with formatted"):
        a.read_cells("Payroll", GRID, locale="de-DE")
    with pytest.raises(ApiError, match="not one niisa shows"):
        a.read_cells("Payroll", GRID, formatted=True, locale="xx")


def unit_calls():
    """A cell's unit comes through the cube's type_dimensions (docs/display-formats.md, unit), as
    its type and format do; describe_model names the dimensions whose units the cube does not use."""
    meta = lambda **a: ("set_metadata", {"sandbox": "sb1", **a})  # noqa: E731
    return [
        ("create_sandbox", {"name": "u"}),
        meta(dimension="Payroll Measure", element="FTE", unit="FTE"),
        meta(dimension="Employee", element="E1", unit="person"),                 # not a type dimension
        ("commit_sandbox", {"sandbox": "sb1"}),
        ("read_cells", {"cube": "Payroll", "cells": GRID}),                     # no type_dimensions: no units
        ("describe_model", {"cube": "Payroll"}),                                # both named as not used
        ("create_sandbox", {"name": "v"}),
        ("set_metadata", {"sandbox": "sb2", "cube": "Payroll", "type_dimensions": ["Payroll Measure"]}),
        ("commit_sandbox", {"sandbox": "sb2"}),
        ("read_cells", {"cube": "Payroll", "cells": GRID}),                     # FTE's unit; E1's not
        ("read_slice", {"cube": "Payroll", "rows": {"dimension": "Employee", "parent": "All Employees"}, "filter": {**CELL, "Payroll Measure": "FTE"}}),
        ("describe_model", {"cube": "Payroll"}),                                # Employee named
        ("create_sandbox", {"name": "w"}),
        ("set_metadata", {"sandbox": "sb3", "cube": "Payroll", "type_dimensions": ["Employee", "Payroll Measure"]}),
        ("read_cells", {"cube": "Payroll", "cells": GRID, "sandbox": "sb3"}),   # E1's unit first, in their order
        ("describe_model", {"cube": "Payroll", "sandbox": "sb3"}),
    ]


def test_rust_matches_on_units(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m"), unit_calls(), guard=False)


def test_units_follow_type_dimensions(tmp_path):
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    a = Api(*load_model_dir(model_dir(tmp_path / "m")))
    s = a.create_sandbox("u")["sandbox"]
    a.set_metadata(sandbox=s, dimension="Payroll Measure", element="FTE", unit="FTE")
    a.set_metadata(sandbox=s, dimension="Employee", element="E1", unit="person")
    a.commit_sandbox(s)
    units = lambda r: [c.get("unit") for c in r["cells"]]  # noqa: E731
    cube = lambda: next(c for c in a.describe_model(cube="Payroll")["cubes"] if c["name"] == "Payroll")  # noqa: E731
    assert units(a.read_cells("Payroll", GRID)) == [None] * 5
    assert cube()["units_not_used"] == ["Employee", "Payroll Measure"]
    s = a.create_sandbox("v")["sandbox"]
    a.set_metadata(sandbox=s, cube="Payroll", type_dimensions=["Payroll Measure"])
    a.commit_sandbox(s)
    assert units(a.read_cells("Payroll", GRID)) == ["FTE", None, None, "FTE", "FTE"]
    assert cube()["units_not_used"] == ["Employee"]
    s = a.create_sandbox("w")["sandbox"]
    a.set_metadata(sandbox=s, cube="Payroll", type_dimensions=["Employee", "Payroll Measure"])
    assert units(a.read_cells("Payroll", GRID, sandbox=s)) == ["person", "person", None, "FTE", "FTE"]
