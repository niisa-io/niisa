# SPDX-License-Identifier: AGPL-3.0-only
"""restructure_cube remove with keep sum (Dec 8, docs/cube-restructure.md): a dimension taken out
of a cube that holds data, each remaining cell the total over it, by weight, as its total (the
element a read that leaves the dimension out looks at) showed it. Every cell it was summed from is
set aside at commit, so a revert or a restore past it puts the cube back as it was. Text cells,
sums with more decimals than the cell's type holds (unless round: true), a dimension with no total
and a sandbox with its own writes to the cube are refused, listed."""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_restructure_remove import INPUTS, cell, plan_doc, every_input, value, sales, export_sales, remove

from niisa_ref.api import Api, ApiError
from niisa_ref.model import Model

NUMBERS = [x for x in INPUTS if x[3] != "Note"]


def sum_doc(weighted: bool = False):
    """The plan, with Product's total weighting its leaves when `weighted` (A at 1/3)."""
    doc = plan_doc()
    if weighted:
        doc["dimensions"][2]["hierarchies"] = {"Products": ["All Products", "  *1/3 A", "  B"]}
    return doc


def api(doc=None, notes=False):
    doc = doc or sum_doc()
    a = Api(Model.from_dict(doc), {})
    a.document = copy.deepcopy(doc)
    a.write_cells(cube="Sales", cells=[{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in (INPUTS if notes else NUMBERS)])
    return a


def totals(a, sandbox=None):
    """Every Sales cell at All Products, as the base reads it, or (sandbox) the cube without Product."""
    out = {}
    for v in ("Actual", "Budget", "Forecast"):
        for m in ("Jan", "Feb", "FY"):
            for meas in ("Units", "Price"):
                names = {"Version": v, "Month": m, "Measure": meas}
                out[(v, m, meas)] = value(a, "Sales", sandbox, **names) if sandbox else value(a, "Sales", None, Product="All Products", **names)
    return out


def test_sums_are_the_totals_and_a_revert_brings_the_cells_back():
    a = api()
    before, was = every_input(a), totals(a)
    sb = a.create_sandbox()["sandbox"]
    out = a.restructure_cube("Sales", [{"remove": "Product", "keep": "sum"}], sandbox=sb)
    assert out["dimensions_removed"] == [{"dimension": "Product", "summed_into": "All Products", "cells_summed": 24, "cells_made": 12,
                                          "cells_dropped": 0}], out
    assert out["rules_rewritten"][0]["now"] == "rule budget for all: [Budget Revenue] = Sales![Version:Budget, Revenue]", out
    assert totals(a, sb) == was
    diff = a.diff_sandbox(sb)
    assert diff["changed_inputs"] == 0 and diff["summed"]["cells"] == 12, diff
    v = a.commit_sandbox(sb)["version"]
    assert len(every_input(a)) == 12
    assert value(a, "Sales", None, Version="Budget", Month="Jan", Measure="Units") == was[("Budget", "Jan", "Units")]
    sb = a.create_sandbox(revert_version=v)["sandbox"]
    assert every_input(a, sb) == before
    a.commit_sandbox(sb)
    assert every_input(a) == before and totals(a) == was


def test_a_restore_past_the_sum_and_a_write_after_it():
    a = api()
    before = every_input(a)
    sb = a.create_sandbox()["sandbox"]
    a.restructure_cube("Sales", [{"remove": "Product"}], sandbox=sb)  # keep left out: sum
    v = a.commit_sandbox(sb)["version"]
    a.write_cells(cube="Sales", cells=[{"cell": {"Version": "Actual", "Month": "Jan", "Measure": "Units"}, "value": "5"}])
    assert value(a, "Sales", None, Version="Actual", Month="Jan", Measure="Units") == "5.00"
    sb = a.create_sandbox(restore_version=v - 1)["sandbox"]
    assert every_input(a, sb) == before
    a.commit_sandbox(sb)
    assert every_input(a) == before


def test_weights_and_rounding():
    a = api(sum_doc(weighted=True))
    sb = a.create_sandbox()["sandbox"]
    with pytest.raises(ApiError) as exc:
        a.restructure_cube("Sales", [{"remove": "Product", "keep": "sum"}], sandbox=sb)
    assert "would sum to more decimals" in exc.value.problem, exc.value.problem
    out = a.restructure_cube("Sales", [{"remove": "Product", "keep": "sum", "round": True}], sandbox=sb)
    assert out["changes"][0]["round"] is True
    # Actual, Jan, Units: A 11 at 1/3 plus B 11 = 14.666... -> 14.67
    assert value(a, "Sales", sb, Version="Actual", Month="Jan", Measure="Units") == "14.67"


@pytest.mark.parametrize("step, setup, problem", [
    ({"remove": "Version", "keep": "sum"}, None, "needs a total"),
    ({"remove": "Product", "keep": "sum"}, "notes", "hold text"),
    ({"remove": "Product", "keep": "sum"}, "write", "This sandbox has 1 write"),
    ({"remove": "Product", "keep": "Budget"}, None, "is not an element"),
    ({"remove": "Product", "keep": "All Products"}, None, "is a total"),
    ({"remove": "Product", "keep": "A", "round": True}, None, "round goes with keep: sum"),
    ({"remove": "Product", "keep": "sum", "round": "yes"}, None, "round is true or false"),
])
def test_refusals(step, setup, problem):
    a = api(notes=setup == "notes")
    sb = a.create_sandbox()["sandbox"]
    if setup == "write":
        a.write_cells(cube="Sales", sandbox=sb, cells=[{"cell": cell("Actual", "Jan", "A", "Units"), "value": "1"}])
    with pytest.raises(ApiError) as exc:
        a.restructure_cube("Sales", [step], sandbox=sb)
    assert problem in exc.value.problem, exc.value.problem


# ----- the Rust server, call for call --------------------------------------------------------------

def sum_dir(tmp_path, doc):
    import json
    d = tmp_path / "plan"
    d.mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(doc))
    return d


READ = ("read_cells", {"cube": "Sales", "cells": [{"Version": v, "Month": m, "Measure": meas} for v in ("Actual", "Forecast")
                                                  for m in ("Jan", "FY") for meas in ("Units", "Price", "Revenue")]})
SUMMARY = ("read_cells", {"cube": "Summary", "cells": [{"Month": "FY", "Summary Measure": "Budget Revenue"}]})


def parity_calls():
    write = ("write_cells", {"cube": "Sales", "cells": [{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in INPUTS]})
    clear = ("write_cells", {"cube": "Sales", "cells": [{"cell": cell("Actual", "Jan", "A", "Note"), "value": ""},
                                                        {"cell": cell("Budget", "Feb", "B", "Note"), "value": ""}]})
    read_in = lambda sb: (READ[0], {**READ[1], "sandbox": sb})  # noqa: E731
    return [write, SUMMARY,
            ("create_sandbox", {"name": "bad"}),
            remove("bad", remove="Version", keep="sum"), remove("bad", remove="Version"), remove("bad", remove="Product", keep="sum"),  # text
            remove("bad", remove="Product", keep="All Products"), remove("bad", remove="Product", keep="A", round=True),
            remove("bad", remove="Product", keep="sum", round="yes"), remove("bad", remove="Product", keep="sum", extra=1),
            ("discard_sandbox", {"sandbox": "bad"}),
            clear,  # v2
            ("create_sandbox", {"name": "w"}),
            ("write_cells", {"sandbox": "w", "cube": "Sales", "cells": [{"cell": cell("Actual", "Jan", "A", "Units"), "value": "1"}]}),
            remove("w", remove="Product", keep="sum"), ("discard_sandbox", {"sandbox": "w"}),
            ("create_sandbox", {"name": "s"}),
            remove("s", remove="Product", keep="sum"), sales("s"), read_in("s"), ("diff_sandbox", {"sandbox": "s"}),
            ("write_cells", {"sandbox": "s", "cube": "Sales", "cells": [{"cell": {"Version": "Forecast", "Month": "Jan", "Measure": "Units"}, "value": "70"}]}),
            read_in("s"), ("diff_sandbox", {"sandbox": "s"}),
            ("create_sandbox", {"name": "copy", "from_sandbox": "s"}), read_in("copy"), ("diff_sandbox", {"sandbox": "copy"}),
            ("discard_sandbox", {"sandbox": "copy"}),
            ("write_cells", {"cube": "Sales", "cells": [{"cell": cell("Budget", "Feb", "A", "Units"), "value": "40"}]}),  # v3: the base moves
            ("refresh_sandbox", {"sandbox": "s"}), read_in("s"), ("diff_sandbox", {"sandbox": "s"}),
            ("commit_sandbox", {"sandbox": "s"}),  # v4
            sales(), READ, SUMMARY, export_sales(), ("describe_model", {"document": True}),
            ("explain_cell", {"cube": "Sales", "cell": {"Version": "Actual", "Month": "Jan", "Measure": "Units"}}),
            ("explain_cell", {"cube": "Sales", "cell": {"Version": "Forecast", "Month": "Jan", "Measure": "Units"}}),
            ("create_sandbox", {"revert_version": 4, "name": "back"}), sales("back"), ("diff_sandbox", {"sandbox": "back"}),
            ("commit_sandbox", {"sandbox": "back"}),  # v5
            sales(), SUMMARY, export_sales(), ("describe_model", {"document": True}),
            ("create_sandbox", {"restore_version": 4, "name": "past"}), sales("past"), read_in("past"),
            ("commit_sandbox", {"sandbox": "past"}),  # v6
            sales(), READ, SUMMARY, export_sales(),
            ("create_sandbox", {"restore_version": 3, "name": "first"}), ("commit_sandbox", {"sandbox": "first"}),  # v7
            sales(), SUMMARY, export_sales()]


def weighted_calls():
    write = ("write_cells", {"cube": "Sales", "cells": [{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in NUMBERS]})
    return [write, ("create_sandbox", {"name": "s"}),
            remove("s", remove="Product", keep="sum"), remove("s", remove="Product", keep="sum", round=True),
            ("read_cells", {"sandbox": "s", "cube": "Sales", "cells": [{"Version": "Actual", "Month": m, "Measure": "Units"} for m in ("Jan", "Feb", "FY")]}),
            ("commit_sandbox", {"sandbox": "s"}), export_sales(),
            ("create_sandbox", {"revert_version": 2, "name": "back"}), ("commit_sandbox", {"sandbox": "back"}), export_sales()]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    from test_rust_server import check_parity
    check_parity(binary, sum_dir(tmp_path, sum_doc()), parity_calls(), guard=False)  # many calls are refusals


def test_rust_matches_with_weights(binary, tmp_path):  # noqa: F811
    from test_rust_server import check_parity
    check_parity(binary, sum_dir(tmp_path, sum_doc(weighted=True)), weighted_calls(), guard=False)


@pytest.mark.parametrize("stop", ["close", "kill", "checkpoint"])
def test_the_sums_and_the_cells_set_aside_survive_a_restart(binary, tmp_path, stop):  # noqa: F811
    """The summed cube (its cells in a load file the commit names), and the cells set aside, as
    the server left them: a revert after the restart brings every cell back, and survives one."""
    import json
    import signal
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(sum_dir(tmp_path, sum_doc()))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        answer = json.loads(out["result"]["content"][0]["text"])
        assert not out["result"]["isError"], (tool, answer)
        return answer

    def cells(server, products=("A", "B")):
        """Every number cell's value, by Product (None: the cube has no Product)."""
        asked = [{"Version": v, "Month": m, **({"Product": p} if p else {}), "Measure": meas}
                 for v in ("Actual", "Budget", "Forecast") for m in ("Jan", "Feb") for p in products for meas in ("Units", "Price")]
        return [(json.dumps(a, sort_keys=True), c["value"]) for a, c in zip(asked, call(server, "read_cells", cube="Sales", cells=asked)["cells"])]

    def stopped(server):
        if stop == "kill":
            server.proc.send_signal(signal.SIGKILL)
            server.proc.wait()
        else:
            server.close()
        if stop == "checkpoint":
            subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)

    s = durable(binary, engine, tmp_path, "1")
    try:
        call(s, "write_cells", cube="Sales", cells=[{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in NUMBERS])
        before = cells(s)
        sid = call(s, "create_sandbox")["sandbox"]
        call(s, "restructure_cube", sandbox=sid, cube="Sales", steps=[{"remove": "Product", "keep": "sum"}])
        assert call(s, "commit_sandbox", sandbox=sid)["version"] == 2
        summed = cells(s, [None])
        assert all(v is not None for _, v in summed), summed
    finally:
        stopped(s)
    assert json.loads((engine / "state.json").read_text())["format"] == 2
    s = durable(binary, engine, tmp_path, "2")
    try:
        assert call(s, "describe_model", cube="Sales")["cubes"][0]["dimensions"] == ["Version", "Month", "Measure"]
        assert cells(s, [None]) == summed
        sid = call(s, "create_sandbox", revert_version=2)["sandbox"]
        call(s, "commit_sandbox", sandbox=sid)
        assert cells(s) == before
    finally:
        stopped(s)
    s = durable(binary, engine, tmp_path, "3")
    try:
        assert call(s, "describe_model", cube="Sales")["cubes"][0]["dimensions"] == ["Version", "Month", "Product", "Measure"]
        assert cells(s) == before
    finally:
        s.close()
