# SPDX-License-Identifier: AGPL-3.0-only
"""Element lists in a rule's target (asked for by the user, Nov 22): [Budget, Product:{Product 1,
Product 2, Product, With Comma}, Value] covers each listed element; names keep inner spaces and may
hold commas (the longest run naming an element). In the reference and in Rust at parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.errors import ModelError, RuleError
from test_rust_engine import binary  # noqa: F401 (a fixture)

PRODUCTS = ["Product 1", "Product 2", "Product 3", "Product, With Comma"]


def doc(rules):
    return {"format": 1, "name": "lists",
            "dimensions": [{"name": "Version", "elements": ["Budget", "Actual"]},
                           {"name": "Product", "hierarchies": {"All": ["All Products"] + [f"  {p}" for p in PRODUCTS]},
                            "attributes": {"Code": {"kind": "alias"}}, "elements": {"Product 3": {"attributes": {"Code": "P3"}}}},
                           {"name": "Measure", "elements": ["Units", "Value"]}],
            "cubes": [{"name": "Sales", "dimensions": ["Version", "Product", "Measure"], "rules": rules}]}


GOOD = 'rule v for leaves: [Budget, Product:{Product 1,  product 2, Product, With Comma}, Value] = [Units] * 10'
DATA = "Version,Product,Measure,value\n" + "".join(f"{v},{p},Units,{k + 1}\n" for v in ("Budget", "Actual") for k, p in enumerate(PRODUCTS))


def api_for(tmp_path, rules):
    d = tmp_path / "m"
    (d / "data").mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(doc(rules)))
    (d / "data" / "Sales.csv").write_text(DATA.replace("Product, With Comma", '"Product, With Comma"'))
    return Api(*load_model_dir(d)), d


def values(api, version):
    cells = [{"Version": version, "Product": p, "Measure": "Value"} for p in PRODUCTS + ["All Products"]]
    return [c["value"] for c in api.read_cells("Sales", cells)["cells"]]


def test_a_list_covers_its_elements(tmp_path):
    api, _ = api_for(tmp_path, [GOOD])
    assert values(api, "Budget") == ["10.00", "20.00", None, "40.00", "70.00"]
    assert values(api, "Actual") == [None] * 5
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Sales", [{"cell": {"Version": "Budget", "Product": "Product 3", "Measure": "Value"}, "value": "5"}])  # not in the list: an input


@pytest.mark.parametrize("rule,message", [
    ("rule r for leaves: [Budget, {Product 1, Product 2}, Value] = 1", "needs its dimension"),
    ("rule r for leaves: [Budget, Product:{Product 1, Prodcut 2}, Value] = 1", "'Prodcut 2' is not an element of dimension 'Product'"),
    ("rule r for leaves: [Value] = [Units, Product:{Product 1, Product 2}]", "only a rule's target can"),
])
def test_errors(rule, message):
    with pytest.raises((RuleError, ModelError)) as exc:
        Model.from_dict(doc([rule]))
    assert message in str(exc.value)


def test_aliases_name_list_elements(tmp_path):
    api, _ = api_for(tmp_path, ['rule v for leaves: [Budget, Product:{P3, Product 1}, Value] = [Units]'])
    assert values(api, "Budget") == ["1.00", None, "3.00", None, "4.00"]


def test_rust_matches(binary, tmp_path):
    from test_rust_compile import python, rust
    from test_rust_server import check_parity
    for k, rules in enumerate([[GOOD], ['rule v for leaves: [Budget, Product:{P3, Product 1}, Value] = [Units]'],
                               ["rule r for leaves: [Budget, {Product 1, Product 2}, Value] = 1"],
                               ["rule r for leaves: [Budget, Product:{Product 1, Prodcut 2}, Value] = 1"],
                               ["rule r for leaves: [Value] = [Units, Product:{Product 1, Product 2}]"]]):
        (tmp_path / f"c{k}").mkdir()
        assert rust(binary, doc(rules), tmp_path / f"c{k}") == python(doc(rules)), rules
    _, d = api_for(tmp_path / "s", [GOOD])
    cells = [{"Version": v, "Product": p, "Measure": m} for v in ("Budget", "Actual") for p in PRODUCTS + ["All Products"] for m in ("Units", "Value")]
    calls = [("read_cells", {"cube": "Sales", "cells": cells}),
             ("write_cells", {"cube": "Sales", "cells": [{"cell": {"Version": "Budget", "Product": "Product 2", "Measure": "Units"}, "value": "7"}]}),
             ("write_cells", {"cube": "Sales", "cells": [{"cell": {"Version": "Budget", "Product": "Product 2", "Measure": "Value"}, "value": "7"}]}),
             ("read_cells", {"cube": "Sales", "cells": cells})]
    check_parity(binary, d, calls, guard=False)
