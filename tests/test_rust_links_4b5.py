# SPDX-License-Identifier: AGPL-3.0-only
"""Links between models (stage plan 4b.5) on the Rust server, against the reference: the link
declarations compile the same, and a models folder holding HR and Gearshop answers the same calls
(HR's Payroll Gross Salary into Gearshop's P_L Wages and salaries, test_links_4b5.py)."""

from __future__ import annotations

import json
import subprocess

import pytest

from test_links_4b5 import gearshop_doc, hr_doc
from test_models_8a6b import FolderServer, compare
from test_rust_compile import compiler, python, rust  # noqa: F401 (a fixture)
from test_rust_engine import binary  # noqa: F401 (a fixture)
from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.export import export_dir
from niisa_ref.model import Model

FTE = [("Budget", "Jul-26", "E1", "CC1", "1"), ("Budget", "Jul-26", "E2", "CC2", "0.5"), ("Budget", "Aug-26", "E1", "CC1", "1"),
       ("Actual", "Jan-27", "E2", "CC1", "1"), ("Forecast", "Jul-26", "E1", "CC1", "1")]


def fte(v, m, e, c, value):
    return {"cell": {"Version": v, "Month": m, "Employee": e, "Cost Centre": c, "Payroll Measure": "FTE"}, "value": value}


def wages(sandbox=None, version="Budget", client="No Client"):
    cells = [{"Versions": version, "Years": y, "Months": m, "Client": client, "Profit_Loss": "Wages and salaries"}
             for y, m in [("2026", "Jul"), ("2026", "Aug"), ("2027", "Jan"), ("2026", "Total Year"), ("All Years", "Total Year")]]
    return ("read_cells", {"model": "Gearshop", "cube": "P_L", "cells": cells, **({"sandbox": sandbox} if sandbox else {})})


@pytest.mark.parametrize("links", [
    None,
    [{"name": "L", "model": "HR", "cube": "Payroll", "map": {"Nope": "Version"}}],
    [{"name": "L", "model": "HR", "map": {"Versions": "Version"}}],
    [{"name": "P_L", "model": "HR", "cube": "Payroll", "map": {"Versions": "Version"}}],
    [{"name": "L", "model": "HR", "cube": "Payroll", "map": {"Versions": "Version"}, "extra": 1}],
    [{"name": "L", "model": "HR", "cube": "Payroll", "map": {}}],
    [{"name": "L", "model": "HR", "cube": "Payroll", "map": {"Versions": 3}}],
    [{"name": "L", "model": "HR", "cube": "Payroll", "map": {"Versions": "Version"}, "type": "float"}],
    [{"name": "#_L", "model": "HR", "cube": "Payroll", "map": {"Versions": "Version"}}],
    "not a list",
], ids=["gearshop", "unknown dimension", "no cube", "cube name", "unknown key", "maps nothing", "bad source", "float", "reserved", "not a list"])
def test_link_declarations_compile_the_same(compiler, tmp_path, links):  # noqa: F811
    doc = gearshop_doc() if links is None else gearshop_doc(links=links, rules=[])
    assert rust(compiler, doc, tmp_path) == python(doc)


def folder(tmp_path):
    root = tmp_path / "models"
    for name, doc in [("gearshop", gearshop_doc()), ("hr", hr_doc())]:
        (root / name).mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(doc))
        export_dir(root / name, root / name / "engine")
    py = mcp_server.Server(models={"Gearshop": Api(Model.from_dict(gearshop_doc()), {}), "HR": Api(Model.from_dict(hr_doc()), {})}, folder=True)
    return root, py


def scripted():
    c = [("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
         wages(), wages(version="Actual"), wages(client="10 Best Bike Seller AG"),
         ("read_cells", {"model": "Gearshop", "cube": "P_L", "cells": [{"Versions": "Budget", "Years": "All Years", "Months": "Total Year",
                                                                     "Client": "All Clients", "Profit_Loss": "Net income"}]}),
         ("read_cells", {"model": "Gearshop", "cube": "Payroll Link", "cells": [{"Versions": "Budget", "Years": "2026", "Months": "Jul"}]}),
         ("create_sandbox", {"model": "Gearshop", "name": "b"}),
         ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E2", "CC2", "1")]}),
         wages(), wages("b"), ("refresh_sandbox", {"model": "Gearshop", "sandbox": "b"}), wages("b"),
         ("create_sandbox", {"model": "HR", "name": "h"}),
         ("write_cells", {"model": "HR", "sandbox": "h", "cube": "Payroll", "cells": [fte("Budget", "Aug-26", "E1", "CC1", "2")]}),
         wages(), ("commit_sandbox", {"model": "HR", "sandbox": "h"}), wages(),
         # an attribute change in HR moves it too, and clearing the inputs empties the link
         ("write_cells", {"model": "HR", "cube": "#_Month", "cells": [{"cell": {"Month": "Jan-27", "#_Month_": "Year"}, "value": "2026"}]}),
         wages(version="Actual"),
         ("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Actual", "Jan-27", "E2", "CC1", "")]}),
         wages(version="Actual"),
         # read only, explained, and the model it reads cannot be renamed
         ("write_cells", {"model": "Gearshop", "cube": "Payroll Link", "cells": [{"cell": {"Versions": "Budget", "Years": "2026", "Months": "Jul"}, "value": "1"}]}),
         ("write_cells", {"model": "Gearshop", "sandbox": "b", "cube": "Payroll Link", "cells": [{"cell": {"Versions": "Budget", "Years": "2026", "Months": "Jul"}, "value": "1"}]}),
         ("explain_cell", {"model": "Gearshop", "cube": "P_L", "cell": {"Versions": "Budget", "Years": "2026", "Months": "Jul", "Client": "No Client",
                                                                     "Profit_Loss": "Wages and salaries"}}),
         ("explain_cell", {"model": "Gearshop", "cube": "Payroll Link", "cell": {"Versions": "Budget", "Years": "2026", "Months": "Aug"}}),
         ("explain_cell", {"model": "Gearshop", "cube": "P_L", "cell": {"Versions": "Budget", "Years": "All Years", "Months": "Total Year",
                                                                     "Client": "No Client", "Profit_Loss": "Wages and salaries"}}),
         ("rename_model", {"model": "HR", "name": "People"}), ("rename_model", {"model": "Gearshop", "name": "Bikes"}),
         ("describe_model", {"model": "Bikes", "cube": "Payroll Link"})]
    return c


def test_links_match_reference(binary, tmp_path):  # noqa: F811
    root, py = folder(tmp_path)
    rust_server = FolderServer(binary, root)
    try:
        compare(py, rust_server, scripted())
    finally:
        rust_server.close()


def test_a_link_to_a_missing_element_is_reported_and_the_models_still_served(binary, tmp_path):  # noqa: F811
    root = tmp_path / "models"
    bad = gearshop_doc(links=[{"name": "L", "model": "HR", "cube": "Payroll", "pins": {"Payroll Measure": "Salary"}, "map": {"Versions": "Version"}}], rules=[])
    for name, doc in [("gearshop", bad), ("hr", hr_doc())]:
        (root / name).mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(doc))
        export_dir(root / name, root / name / "engine")
    ask = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "describe_model", "arguments": {}}}) + "\n"
    out = subprocess.run([str(binary), "serve", str(root), "--models", "--memory-only"], input=ask, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "links between models were not filled: " in out.stderr
    assert "'Salary' is not an element of dimension 'Payroll Measure'" in out.stderr
    assert [m["name"] for m in json.loads(json.loads(out.stdout)["result"]["content"][0]["text"])["models"]] == ["Gearshop", "HR"]


def test_a_link_sums_a_dimension_with_several_hierarchies_at_its_first_hierarchy(binary, tmp_path):  # noqa: F811
    """A dimension the link neither maps nor pins is summed at the element a read would use: its
    default, else the top of its first hierarchy. An alternative hierarchy (Employee by Grade,
    Cost Centre by Region) used to leave the link unfilled: "has no single top element"."""
    def hr_two():
        doc = hr_doc()
        for d in doc["dimensions"]:
            if d["name"] == "Employee":
                d["hierarchies"]["By Grade"] = ["All Grades", "  Senior", "    E1", "  Junior", "    E2"]
            if d["name"] == "Cost Centre":
                d["hierarchies"]["By Region"] = ["All Regions", "  North", "    CC1", "    CC2"]
        return doc

    calls = [("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
             wages(), wages(version="Actual"), wages(version="Forecast"),
             ("read_cells", {"model": "Gearshop", "cube": "Payroll Link", "cells": [{"Versions": "Budget", "Years": "2026", "Months": "Jul"}]})]
    answers = []
    for hr in (hr_doc(), hr_two()):
        root = tmp_path / ("two" if answers else "one") / "models"
        for name, doc in [("gearshop", gearshop_doc()), ("hr", hr)]:
            (root / name).mkdir(parents=True)
            (root / name / "model.json").write_text(json.dumps(doc))
            export_dir(root / name, root / name / "engine")
        py = mcp_server.Server(models={"Gearshop": Api(Model.from_dict(gearshop_doc()), {}), "HR": Api(Model.from_dict(hr), {})}, folder=True)
        rust_server = FolderServer(binary, root)
        try:
            compare(py, rust_server, calls)
            got = [rust_server.handle({"jsonrpc": "2.0", "id": 100 + i, "method": "tools/call", "params": {"name": t, "arguments": a}})
                   for i, (t, a) in enumerate(calls[1:])]
        finally:
            rust_server.close()
        answers.append([[c.get("value") for c in json.loads(g["result"]["content"][0]["text"]).get("cells", [{"value": "error"}])] for g in got])
    assert any(v for row in answers[0] for v in row), answers[0]
    assert answers[1] == answers[0]


def test_a_link_cube_is_kept_on_disk(binary, tmp_path):  # noqa: F811
    """Nov 28: a fill writes its link cube's file, so a restart starts from the link's values.
    In safe mode links are not filled at all: the values seen there come from the file."""
    root, _ = folder(tmp_path)
    link = ("read_cells", {"model": "Gearshop", "cube": "Payroll Link", "cells": [{"Versions": "Budget", "Years": "2026", "Months": "Jul"}]})

    def call(s, i, tool, args):
        r = s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        return json.loads(r["result"]["content"][0]["text"])

    s = FolderServer(binary, root, durable=True)
    assert "committed_version" in call(s, 1, "write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]})
    filled = call(s, 2, *link)["cells"][0]["value"]
    s.close()
    assert filled not in (None, "0", "0.00")
    safe = FolderServer.__new__(FolderServer)
    safe.stderr_file = None
    safe.proc = subprocess.Popen([str(binary), "serve", str(root), "--models", "--safe"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
    assert call(safe, 1, *link)["cells"][0]["value"] == filled
    safe.close()
