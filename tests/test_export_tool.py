# SPDX-License-Identifier: AGPL-3.0-only
"""export (MCP): a cube's inputs (or with rule values), a dimension's rows, its attribute values or a
cube's rules, as CSV text or a file in the import folder; the dimension export loads back with
load_dimension. The Rust server answers as the reference does."""

from __future__ import annotations

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity


def calls():
    e = lambda **a: ("export", a)  # noqa: E731
    return [
        e(what="cube", name="Payroll"), e(what="cube", name="Payroll", rule_values=True),
        e(what="dimension", name="Employee"), e(what="attributes", name="Employee"), e(what="rules", name="Payroll"),
        e(what="nope", name="Payroll"), e(what="cube"), e(what="cube", name="Nope"), e(what="dimension", name="Nope"),
        e(what="dimension", name="Employee", rule_values=True), e(what="cube", name="Payroll", rule_values="yes"),
        e(what="cube", name="Payroll", file="../x.csv"), e(what="cube", name="Payroll", file="x.xlsx"),
    ]


def test_reference_answers(tmp_path):
    from niisa_ref.api import Api
    from niisa_ref.data import load_model_dir
    model, data = load_model_dir(model_dir(tmp_path / "m", True))
    api = Api(model, data)
    api.import_dir = tmp_path / "import"
    dim = api.export("dimension", "Employee")
    assert dim["content"].startswith("element,parent,weight,type\nAll Employees,,,total\n") and dim["rows"] == 6
    assert api.export("cube", "Payroll", rule_values=True)["rows"] == 6 and api.export("cube", "Payroll")["rows"] == 3
    assert "8000.00" in api.export("attributes", "Employee")["content"]
    r = api.export("dimension", "Employee", file="employees.csv")
    assert r["file"] == "employees.csv" and (tmp_path / "import" / "employees.csv").read_text() == dim["content"]
    back = api.load_dimension("Employee", file="employees.csv", dry_run=True)  # the export loads back: nothing to add
    assert back["elements_added"] == 0 and back["moved"] == 0, back


def test_rust_matches(binary, tmp_path):  # noqa: F811
    check_parity(binary, model_dir(tmp_path / "m", True), calls(), guard=False)
