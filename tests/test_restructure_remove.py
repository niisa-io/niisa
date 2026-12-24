# SPDX-License-Identifier: AGPL-3.0-only
"""restructure_cube remove with keep (Dec 7, docs/cube-restructure.md): a dimension taken out of a
cube that holds data, the cube keeping the cells on one leaf of it. Rules that name the kept leaf
lose that item; any other use of the dimension refuses the step, listed. The cells on the other
elements are dropped at commit and set aside: a revert or a restore past the commit writes them
back, with the dimension."""

from __future__ import annotations

from decimal import Decimal

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)

from niisa_ref.api import Api, ApiError
from niisa_ref.model import Model

MONTHS = ["Jan", "Feb"]


def plan_doc():
    return {"format": 1, "name": "Plan",
            "dimensions": [
                {"name": "Version", "elements": ["Actual", "Budget", "Forecast"]},
                {"name": "Month", "hierarchies": {"Calendar": ["FY"] + [f"  {m}" for m in MONTHS]}},
                {"name": "Product", "hierarchies": {"Products": ["All Products", "  A", "  B"]}},
                {"name": "Measure", "elements": {"Units": {}, "Price": {}, "Revenue": {}, "Note": {"type": "text"}}},
                {"name": "Summary Measure", "elements": ["Budget Revenue"]}],
            "cubes": [{"name": "Sales", "dimensions": ["Version", "Month", "Product", "Measure"],
                       "type_dimensions": ["Measure"],
                       "rules": ["rule revenue for leaves: [Revenue] = [Units] * [Price]"]},
                      {"name": "Summary", "dimensions": ["Month", "Summary Measure"],
                       "rules": ["rule budget for all: [Budget Revenue] = Sales![Version:Budget, Product:All Products, Revenue]"]}]}


def cell(version, month, product, measure):
    return {"Version": version, "Month": month, "Product": product, "Measure": measure}


INPUTS = [(v, m, p, meas, val) for v, base in (("Actual", 10), ("Budget", 20), ("Forecast", 30))
          for m in MONTHS for p in ("A", "B") for meas, val in (("Units", base + len(p)), ("Price", 2))] + \
         [("Actual", "Jan", "A", "Note", "late"), ("Budget", "Feb", "B", "Note", "plan")]


def api():
    a = Api(Model.from_dict(plan_doc()), {})
    a.document = plan_doc()
    a.write_cells(cube="Sales", cells=[{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in INPUTS])
    return a


def every_input(a, sandbox=None):
    """Every input of Sales, by element names, as export would list them."""
    model = a._model(sandbox)
    cube = model.cubes["Sales"]
    cells = a._engine(sandbox).input_cells().get("Sales") or {}
    return {tuple(sorted((d.name, d.elements[e].name) for d, e in zip(cube.dims, k))): v for k, v in cells.items()}


def value(a, cube, sandbox=None, **names):
    return a.read_cells(cube=cube, cells=[names], sandbox=sandbox)["cells"][0]["value"]


def test_remove_keeps_one_slice_and_a_revert_brings_the_rest_back():
    a = api()
    before = every_input(a)
    summary = value(a, "Summary", Month="FY", **{"Summary Measure": "Budget Revenue"})
    sb = a.create_sandbox()["sandbox"]
    out = a.restructure_cube("Sales", [{"remove": "Version", "keep": "Budget"}], sandbox=sb)
    assert out["dimensions_removed"] == [{"dimension": "Version", "kept": "Budget", "cells_kept": 9, "cells_dropped": 17}], out
    assert out["rules_rewritten"] == [{"cube": "Summary", "rule": "budget",
                                       "was": "rule budget for all: [Budget Revenue] = Sales![Version:Budget, Product:All Products, Revenue]",
                                       "now": "rule budget for all: [Budget Revenue] = Sales![Product:All Products, Revenue]"}], out
    assert a.describe_model(sandbox=sb, cube="Sales")["cubes"][0]["dimensions"] == ["Month", "Product", "Measure"]
    assert value(a, "Sales", sb, Month="Jan", Product="A", Measure="Units") == value(a, "Sales", None, Version="Budget", Month="Jan",
                                                                                     Product="A", Measure="Units")
    assert value(a, "Summary", sb, Month="FY", **{"Summary Measure": "Budget Revenue"}) == summary
    v = a.commit_sandbox(sb)["version"]
    kept = every_input(a)
    assert kept == {tuple(x for x in k if x[0] != "Version"): v for k, v in before.items() if ("Version", "Budget") in k}
    assert value(a, "Summary", Month="FY", **{"Summary Measure": "Budget Revenue"}) == summary
    sb = a.create_sandbox(revert_version=v)["sandbox"]
    assert every_input(a, sb) == before
    a.commit_sandbox(sb)
    assert every_input(a) == before
    assert value(a, "Summary", Month="FY", **{"Summary Measure": "Budget Revenue"}) == summary
    doc = a.describe_model(document=True)["document"]
    assert next(c for c in doc["cubes"] if c["name"] == "Summary")["rules"][0].endswith("Sales![Version:Budget, Product:All Products, Revenue]")
    assert "removed_at" not in next(c for c in doc["cubes"] if c["name"] == "Sales")


def test_a_restore_past_a_remove_brings_the_cells_back():
    a = api()
    before = every_input(a)
    sb = a.create_sandbox()["sandbox"]
    a.restructure_cube("Sales", [{"remove": "Version", "keep": "Budget"}], sandbox=sb)
    v = a.commit_sandbox(sb)["version"]
    a.write_cells(cube="Sales", cells=[{"cell": {"Month": "Jan", "Product": "A", "Measure": "Units"}, "value": "99"}])
    sb = a.create_sandbox(restore_version=v - 1)["sandbox"]
    assert every_input(a, sb) == before
    a.commit_sandbox(sb)
    assert every_input(a) == before


@pytest.mark.parametrize("step, rules, problem", [
    ({"remove": "Version"}, [], "needs a total"),  # keep left out is sum; Version is flat
    ({"remove": "Version", "keep": "sum"}, [], "needs a total"),
    ({"remove": "Version", "keep": "Plan"}, [], "is not an element"),
    ({"remove": "Month", "keep": "FY"}, [], "is a total"),
    ({"remove": "Nope", "keep": "A"}, [], "has no dimension"),
    ({"remove": "Version", "keep": "Actual"}, [], "1 rule"),  # Summary reads Budget
    ({"remove": "Version", "keep": "Budget"}, ["rule bud for totals: [Budget, Units] = [Actual, Units] * 2"], "1 rule"),
    ({"remove": "Version", "keep": "Budget"}, ["rule f for totals: [Forecast, Units] = 1"], "1 rule"),
    ({"remove": "Month", "keep": "Jan"}, ["rule p for totals: [Price] = [Price, Month:prev(Month)]"], "2 rules"),  # and Summary follows Month
])
def test_refusals(step, rules, problem):
    a = api()
    sb = a.create_sandbox()["sandbox"]
    for i, r in enumerate(rules):
        a.save_rule("Sales", sandbox=sb, rule=r)
    with pytest.raises(ApiError) as exc:
        a.restructure_cube("Sales", [step], sandbox=sb)
    assert problem in exc.value.problem, exc.value.problem
    assert a.describe_model(sandbox=sb, cube="Sales")["cubes"][0]["dimensions"] == ["Version", "Month", "Product", "Measure"]


def test_values_are_decimal_inputs():
    assert isinstance(every_input(api())[(("Measure", "Units"), ("Month", "Jan"), ("Product", "A"), ("Version", "Actual"))], (Decimal, str))


# ----- the Rust server, call for call --------------------------------------------------------------

def plan_dir(tmp_path):
    import json
    d = tmp_path / "plan"
    d.mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(plan_doc()))
    return d


def sales(sandbox=None):
    return ("describe_model", {"cube": "Sales", **({"sandbox": sandbox} if sandbox else {})})


def export_sales():
    return ("export", {"what": "cube", "name": "Sales"})


def remove(sandbox, cube="Sales", **step):
    return ("restructure_cube", {"sandbox": sandbox, "cube": cube, "steps": [step]})


SUMMARY = ("read_cells", {"cube": "Summary", "cells": [{"Month": "FY", "Summary Measure": "Budget Revenue"}]})


def parity_calls():
    write = ("write_cells", {"cube": "Sales", "cells": [{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in INPUTS]})
    return [write, SUMMARY,
            ("create_sandbox", {"name": "bad"}),
            remove("bad", remove="Version"), remove("bad", remove="Version", keep="sum"), remove("bad", remove="Version", keep="Plan"),
            remove("bad", remove="Version", keep=3), remove("bad", remove="Month", keep="FY"), remove("bad", remove="Nope", keep="A"),
            remove("bad", remove="Version", keep="Actual"), remove("bad", remove="Version", keep="Budget", sum=True),
            remove("bad", cube="Summary", remove="Month", keep="Jan"),
            ("restructure_cube", {"sandbox": "bad", "cube": "Sales", "steps": [{"remove": "Version", "keep": "Budget"}, {"remove": "Product", "keep": "A"}]}),
            ("save_rule", {"sandbox": "bad", "cube": "Sales", "rule": "rule bud for totals: [Budget, Units] = [Actual, Units] * 2"}),
            remove("bad", remove="Version", keep="Budget"),
            ("discard_sandbox", {"sandbox": "bad"}),
            ("create_sandbox", {"name": "r"}),
            remove("r", remove="Version", keep="Budget"), sales("r"),
            ("read_cells", {"sandbox": "r", "cube": "Sales", "cells": [{"Month": "Jan", "Product": "A", "Measure": "Revenue"},
                                                                         {"Month": "Feb", "Product": "B", "Measure": "Note"}]}),
            ("diff_sandbox", {"sandbox": "r"}), ("commit_sandbox", {"sandbox": "r"}),  # v2
            sales(), SUMMARY, export_sales(), ("describe_model", {"document": True}),
            ("create_sandbox", {"revert_version": 2, "name": "back"}), sales("back"), ("diff_sandbox", {"sandbox": "back"}),
            ("commit_sandbox", {"sandbox": "back"}),  # v3
            sales(), SUMMARY, export_sales(), ("describe_model", {"document": True}),
            ("create_sandbox", {"name": "again"}), remove("again", remove="Version", keep="Budget"), ("commit_sandbox", {"sandbox": "again"}),  # v4
            ("write_cells", {"cube": "Sales", "cells": [{"cell": {"Month": "Jan", "Product": "A", "Measure": "Units"}, "value": "99"}]}),  # v5
            ("create_sandbox", {"restore_version": 3, "name": "past"}), sales("past"), ("commit_sandbox", {"sandbox": "past"}),  # v6
            sales(), SUMMARY, export_sales(), ("describe_model", {"document": True}),
            ("explain_cell", {"cube": "Sales", "cell": cell("Actual", "Jan", "A", "Units")})]


def test_rust_matches(binary, tmp_path):  # noqa: F811
    from test_rust_server import check_parity
    check_parity(binary, plan_dir(tmp_path), parity_calls(), guard=False)  # many calls are refusals


@pytest.mark.parametrize("stop", ["close", "kill", "checkpoint"])
def test_a_removed_dimension_and_its_dropped_cells_survive_a_restart(binary, tmp_path, stop):  # noqa: F811
    """The cube without the dimension, and the cells set aside, as the server left them: a
    revert after the restart brings every cell back."""
    import json
    import signal
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(plan_dir(tmp_path))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        answer = json.loads(out["result"]["content"][0]["text"])
        assert not out["result"]["isError"], (tool, answer)
        return answer

    def cells(server, versions=("Actual", "Budget", "Forecast")):
        """Every input cell's value, by Version (None: the cube has no Version)."""
        asked = [{**({"Version": v} if v else {}), "Month": m, "Product": p, "Measure": meas}
                 for v in versions for m in MONTHS for p in ("A", "B") for meas in ("Units", "Price", "Note")]
        return [(json.dumps(a, sort_keys=True), c["value"]) for a, c in zip(asked, call(server, "read_cells", cube="Sales", cells=asked)["cells"])]

    s = durable(binary, engine, tmp_path, "1")
    try:
        call(s, "write_cells", cube="Sales", cells=[{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in INPUTS])
        before = cells(s)
        sid = call(s, "create_sandbox")["sandbox"]
        call(s, "restructure_cube", sandbox=sid, cube="Sales", steps=[{"remove": "Version", "keep": "Budget"}])
        assert call(s, "commit_sandbox", sandbox=sid)["version"] == 2
        kept = cells(s, [None])
        assert kept == [(json.dumps({k: v for k, v in json.loads(a).items() if k != "Version"}, sort_keys=True), x)
                        for a, x in before if json.loads(a)["Version"] == "Budget"]
    finally:
        if stop == "kill":
            s.proc.send_signal(signal.SIGKILL)
            s.proc.wait()
        else:
            s.close()
    # Dec 8: builds before remove read the cube wrongly through its reshape (and stopped):
    # state.json says format 2, which they refuse, and a checkpoint keeps it
    state = lambda: json.loads((engine / "state.json").read_text())["format"]  # noqa: E731
    assert state() == 2
    if stop == "checkpoint":
        subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
        assert state() == 2
    s = durable(binary, engine, tmp_path, "2")
    try:
        assert call(s, "describe_model", cube="Sales")["cubes"][0]["dimensions"] == ["Month", "Product", "Measure"]
        assert cells(s, [None]) == kept
        sid = call(s, "create_sandbox", revert_version=2)["sandbox"]
        call(s, "commit_sandbox", sandbox=sid)
        assert cells(s) == before
    finally:
        # Dec 8: the cells brought back are in a load file the commit names: replayed from the
        # log after a kill, in the cube's file after a checkpoint
        if stop == "kill":
            s.proc.send_signal(signal.SIGKILL)
            s.proc.wait()
        else:
            s.close()
    if stop == "checkpoint":
        subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
    s = durable(binary, engine, tmp_path, "3")
    try:
        assert call(s, "describe_model", cube="Sales")["cubes"][0]["dimensions"] == ["Version", "Month", "Product", "Measure"]
        assert cells(s) == before
    finally:
        s.close()


# ----- the cube's own rules reading another cube that has the dimension (Dec 8) ----------------------
# Found on the sales model: Monthly Sales' rules read FX![Currency:USD], and FX has Version. Such a
# read follows the cell's Version, which every cell left has at keep: it gets Version:keep pinned.

def rates_doc():
    doc = plan_doc()
    next(d for d in doc["dimensions"] if d["name"] == "Measure")["elements"]["Cost"] = {}
    doc["dimensions"].append({"name": "Rate Measure", "elements": ["Rate"]})
    doc["cubes"].append({"name": "Rates", "dimensions": ["Version", "Product", "Rate Measure"]})
    sales_cube = next(c for c in doc["cubes"] if c["name"] == "Sales")
    sales_cube["rules"] = sales_cube["rules"] + ["rule cost for leaves: [Cost] = [Units] * Rates![Rate]"]
    return doc


RATES = [("Actual", "A", "1.5"), ("Budget", "A", "2.5"), ("Budget", "B", "3"), ("Forecast", "B", "4")]


def rates_calls():
    write = ("write_cells", {"cube": "Sales", "cells": [{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in INPUTS]})
    rates = ("write_cells", {"cube": "Rates", "cells": [{"cell": {"Version": v, "Product": p, "Rate Measure": "Rate"}, "value": x} for v, p, x in RATES]})
    costs = [{"Month": "Jan", "Product": p, "Measure": "Cost"} for p in ("A", "B", "All Products")]

    def read(sandbox=None, version="Budget"):
        cells = [dict(c, **({"Version": version} if version else {})) for c in costs]
        return ("read_cells", {"cube": "Sales", "cells": cells, **({"sandbox": sandbox} if sandbox else {})})
    return [write, rates, read(), read(version="Actual"),
            ("create_sandbox", {"name": "r"}), remove("r", remove="Version", keep="Budget"), read("r", None),
            ("commit_sandbox", {"sandbox": "r"}), read(None, None), ("describe_model", {"cube": "Sales"}),
            ("create_sandbox", {"revert_version": 3, "name": "back"}), ("commit_sandbox", {"sandbox": "back"}),
            read(), read(version="Actual"), ("describe_model", {"cube": "Sales"})]


def test_a_read_of_another_cube_with_the_dimension_is_pinned_at_keep():
    a = Api(Model.from_dict(rates_doc()), {})
    a.document = rates_doc()
    for tool, args in rates_calls()[:2]:
        getattr(a, tool)(**args)
    budget = [c["value"] for c in a.read_cells(**rates_calls()[2][1])["cells"]]
    assert budget[0] is not None and budget[0] != "0"
    sb = a.create_sandbox()["sandbox"]
    out = a.restructure_cube("Sales", [{"remove": "Version", "keep": "Budget"}], sandbox=sb)
    assert {"cube": "Sales", "rule": "cost", "was": "rule cost for leaves: [Cost] = [Units] * Rates![Rate]",
            "now": "rule cost for leaves: [Cost] = [Units] * Rates![Rate, Version:Budget]"} in out["rules_rewritten"], out
    cells = [{k: v for k, v in c.items() if k != "Version"} for c in rates_calls()[2][1]["cells"]]
    assert [c["value"] for c in a.read_cells(cube="Sales", cells=cells, sandbox=sb)["cells"]] == budget
    a.commit_sandbox(sb)
    assert [c["value"] for c in a.read_cells(cube="Sales", cells=cells)["cells"]] == budget


def test_rust_matches_with_a_read_of_another_cube(binary, tmp_path):  # noqa: F811
    import json
    from test_rust_server import check_parity
    d = tmp_path / "rates"
    d.mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(rates_doc()))
    check_parity(binary, d, rates_calls(), guard=False)


def test_a_restore_reads_the_history_files_of_the_dropped_cells(binary, tmp_path):  # noqa: F811
    """Dec 8: the set-aside streams each dropped cell's history from the history files a
    checkpoint wrote, as well as the commits' since: a restore to before both gives the cell's
    value then, not its value at the drop."""
    import json
    import subprocess
    from niisa_ref.export import export_dir
    from test_rust_rules_8a3 import durable
    engine = export_dir(plan_dir(tmp_path))

    def call(server, tool, **args):
        out = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        answer = json.loads(out["result"]["content"][0]["text"])
        assert not out["result"]["isError"], (tool, answer)
        return answer

    units = lambda v: {"cell": cell(v, "Jan", "A", "Units")}  # noqa: E731
    s = durable(binary, engine, tmp_path, "1")
    try:
        call(s, "write_cells", cube="Sales", cells=[{**units("Actual"), "value": "1"}, {**units("Forecast"), "value": "5"}])  # v1
        call(s, "write_cells", cube="Sales", cells=[{**units("Actual"), "value": "2"}])  # v2
    finally:
        s.close()
    subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)  # v1, v2 into history files
    s = durable(binary, engine, tmp_path, "2")
    try:
        call(s, "write_cells", cube="Sales", cells=[{**units("Actual"), "value": "3"}, {**units("Forecast"), "value": None}])  # v3
        sid = call(s, "create_sandbox")["sandbox"]
        call(s, "restructure_cube", sandbox=sid, cube="Sales", steps=[{"remove": "Version", "keep": "Budget"}])
        assert call(s, "commit_sandbox", sandbox=sid)["version"] == 4

        def at(version):
            sid = call(s, "create_sandbox", restore_version=version)["sandbox"]
            got = [c["value"] for c in call(s, "read_cells", sandbox=sid, cube="Sales", cells=[units("Actual")["cell"], units("Forecast")["cell"]])["cells"]]
            call(s, "discard_sandbox", sandbox=sid)
            return got
        assert at(1) == ["1.00", "5.00"]  # from the history files (a cleared cell too)
        assert at(2) == ["2.00", "5.00"]
        assert at(3) == ["3.00", None]  # the value at the drop
    finally:
        s.close()


def brought_calls():
    """Dec 8 (load back directly): a revert past a remove keeps the numbers it brings back in the
    sandbox's engine, counted, not listed: a write over one of them, a copy of the sandbox, a
    refresh after the base moved, a rule change and a delete in the same sandbox (rebuilds from
    the base), then the commit, which loads them."""
    write = ("write_cells", {"cube": "Sales", "cells": [{"cell": cell(v, m, p, meas), "value": str(val)} for v, m, p, meas, val in INPUTS]})
    ac, fc, bc = cell("Actual", "Jan", "A", "Units"), cell("Forecast", "Feb", "B", "Price"), cell("Budget", "Feb", "A", "Units")
    look = lambda sb: ("read_cells", {"sandbox": sb, "cube": "Sales", "cells": [ac, fc, bc, cell("Actual", "FY", "All Products", "Revenue")]})  # noqa: E731
    return [write,
            ("create_sandbox", {"name": "r"}), remove("r", remove="Version", keep="Budget"), ("commit_sandbox", {"sandbox": "r"}),  # v2
            ("create_sandbox", {"revert_version": 2, "name": "back"}), look("back"),
            ("write_cells", {"sandbox": "back", "cube": "Sales", "cells": [{"cell": ac, "value": "7"}]}),  # over a cell brought back
            ("diff_sandbox", {"sandbox": "back"}), ("describe_model", {}),
            ("create_sandbox", {"from_sandbox": "back", "name": "copy"}), look("copy"), ("diff_sandbox", {"sandbox": "copy"}),
            ("discard_sandbox", {"sandbox": "copy"}),
            ("write_cells", {"cube": "Sales", "cells": [{"cell": {"Month": "Feb", "Product": "A", "Measure": "Units"}, "value": "5"}]}),  # v3
            ("refresh_sandbox", {"sandbox": "back"}), look("back"), ("diff_sandbox", {"sandbox": "back"}),
            ("save_rule", {"sandbox": "back", "cube": "Sales", "rule": "rule revenue for leaves: [Revenue] = [Units] * [Price] * 2"}), look("back"),
            ("delete_element", {"sandbox": "back", "dimension": "Product", "element": "B"}), look("back"), ("diff_sandbox", {"sandbox": "back"}),
            ("commit_sandbox", {"sandbox": "back"}),  # v4
            sales(), export_sales(), SUMMARY,
            ("read_cells", {"cube": "Sales", "cells": [ac, bc, cell("Forecast", "Jan", "A", "Price"), cell("Actual", "FY", "All Products", "Units")]}),
            ("explain_cell", {"cube": "Sales", "cell": cell("Forecast", "Jan", "A", "Price")}), ("explain_cell", {"cube": "Sales", "cell": ac})]


def test_rust_matches_bringing_back(binary, tmp_path):  # noqa: F811
    from test_rust_server import check_parity
    check_parity(binary, plan_dir(tmp_path), brought_calls(), guard=False)


def test_the_cells_brought_back_are_counted_and_loaded(binary, tmp_path):  # noqa: F811
    """What the calls above give, checked: 2 of 3 versions x 12 months x 2 products x 2 measures
    are brought back, less the one written over; every one is in the base after the commit."""
    import json
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    s = RustServer(binary, export_dir(plan_dir(tmp_path)))
    try:
        got = {}
        for i, (tool, args) in enumerate(brought_calls(), start=2):
            out = s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
            got.setdefault(tool, []).append(json.loads(out["result"]["content"][0]["text"]))
        # 2 versions dropped x 2 months x 2 products x 2 measures: 16 numbers and the text 'late' (a write)
        made = got["create_sandbox"][1]
        assert (made["brought_back"], made["writes"]) == (16, 1), made
        diff = got["diff_sandbox"][0]
        assert diff["brought_back"]["cells"] == 15 and diff["changed_inputs"] == 2, diff  # the write of 7 over one, the text
        assert got["read_cells"][0]["cells"][0]["value"] == "11.00"  # Actual Jan A Units, brought back
        assert got["diff_sandbox"][1]["brought_back"]["cells"] == 15  # the copy
        assert got["read_cells"][2]["cells"][2]["value"] == "5.00"  # the base's write, refreshed in
        assert got["diff_sandbox"][3]["brought_back"]["cells"] == 7  # product B deleted: its 8 cleared
        assert got["commit_sandbox"][1]["cells_changed"] == got["diff_sandbox"][3]["changed_inputs"] + 7
        base = [c["value"] for c in got["read_cells"][-1]["cells"]]
        # the write over a cell brought back, the base's, one brought back (Price 2), Actual Units: 7 + 11 (Feb A, brought back)
        assert base == ["7.00", "5.00", "2.00", "18.00"], base
    finally:
        s.close()
