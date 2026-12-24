# SPDX-License-Identifier: AGPL-3.0-only
"""A structure change in a model whose rules stet: the ledger of the compiled model lists the
companion cube of held inputs, which a recompile makes again only after the ledger is applied.
Both engines must accept the change and keep the held inputs."""

from __future__ import annotations

import json

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_moves_8b import model_dir
from test_rust_server import check_parity

RULE = 'rule g for leaves: [Payroll Measure:FTE] = if(Employee = "E1", stet, input([Payroll Measure:FTE]) * 2)'
FTE = [{"Version": "Budget", "Month": "Jul-26", "Employee": e, "Cost Centre": "CC1", "Payroll Measure": "FTE"} for e in ("E1", "E2", "E3", "E4")]


def test_a_structure_change_after_a_stet_rule_matches_reference(binary, tmp_path):  # noqa: F811
    calls = [("create_sandbox", {"name": "s"}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULE}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             ("create_sandbox", {"name": "t"}),
             ("add_elements", {"sandbox": "sb2", "dimension": "Employee", "elements": ["E4"]}),
             ("write_cells", {"sandbox": "sb2", "cube": "Payroll", "cells": [{"cell": FTE[0], "value": "5"}, {"cell": FTE[3], "value": "3"}]}),
             ("read_cells", {"sandbox": "sb2", "cube": "Payroll", "cells": FTE}),
             ("commit_sandbox", {"sandbox": "sb2"}),
             ("read_cells", {"cube": "Payroll", "cells": FTE}),
             ("create_sandbox", {"name": "u"}),
             ("set_metadata", {"sandbox": "sb3", "object": "cube", "name": "Payroll", "description": "after"}),
             ("commit_sandbox", {"sandbox": "sb3"}),
             ("read_cells", {"cube": "Payroll", "cells": FTE})]
    check_parity(binary, model_dir(tmp_path / "m"), calls, guard=False)


def link_calls():
    """Gearshop: a rule that stets, committed; then a link saved and saved again with a wider type."""
    from test_links_mcp_8b import GROSS, gross
    bk = lambda tool, **a: (tool, {"model": "Gearshop", **a})  # noqa: E731
    stet = 'rule s for leaves: [Versions:Bud. rev.] = if(Client = "No Client", stet, input([Versions:Bud. rev.]) * 2)'
    return [
        bk("create_sandbox", name="stet"),
        bk("write_cells", sandbox="sb1", cube="P_L", cells=[{"cell": c, "value": v} for c, v in zip(HELD, ("7", "3"))]),
        bk("save_rule", sandbox="sb1", cube="P_L", rule=stet),
        bk("commit_sandbox", sandbox="sb1"),
        held(),
        bk("create_sandbox", name="link"),
        bk("save_link", sandbox="sb2", link=GROSS),
        bk("commit_sandbox", sandbox="sb2"),
        gross(),
        bk("create_sandbox", name="relink"),
        bk("save_link", sandbox="sb3", link={**GROSS, "type": "fixed(8)"}),
        bk("commit_sandbox", sandbox="sb3"),
        gross(), bk("describe_model", cube="Gross"), held(),
    ]


HELD = [{"Versions": "Bud. rev.", "Years": "2026", "Months": "Jul", "Client": c, "Profit_Loss": "Revenue"} for c in ("No Client", "10 Best Bike Seller AG")]


def held():
    """The input held under the rule where it stets (No Client) and a calculated cell beside it."""
    return ("read_cells", {"model": "Gearshop", "cube": "P_L", "cells": HELD})


def test_a_link_saved_in_a_model_whose_rules_stet(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, py_handle
    from test_rust_links_4b5 import folder
    from test_rust_server import same
    root, py = folder(tmp_path)

    def call(server, i, tool, args):
        return server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})

    rust = FolderServer(binary, root, durable=True)
    try:
        for i, (tool, args) in enumerate(link_calls(), start=2):
            expected = py_handle(py, {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
            got = call(rust, i, tool, args)
            assert not got["result"]["isError"], (tool, got["result"]["content"][0]["text"])
            same(expected, got)
        values = [c["value"] for c in json.loads(got["result"]["content"][0]["text"])["cells"]]
        assert values == ["7.00", "6.00"]  # held where the rule stets; 3 * 2 beside it
    finally:
        rust.close()
    # Restarted from its directory: the log replays the held input into the companion cube.
    rust = FolderServer(binary, root, durable=True)
    try:
        tool, args = held()
        assert [c["value"] for c in json.loads(call(rust, 1, tool, args)["result"]["content"][0]["text"])["cells"]] == values
    finally:
        rust.close()


def test_a_new_dimension_with_attributes_after_a_stet_rule(binary, tmp_path, monkeypatch):  # noqa: F811
    """Nov 27 (a user's model): a cube's rule stets, so its companion #_input_C is the last cube; a
    new dimension with an attribute adds a cube, which takes the companion's place, and the
    commit read each new attribute cell's old value in the companion (a panic: index out of
    bounds). The commit now takes a sandbox's cells to the base's ids by name."""
    d = model_dir(tmp_path / "m")
    imp = tmp_path / "import"
    imp.mkdir()
    monkeypatch.setenv("NIISA_IMPORT_DIR", str(imp))
    (imp / "wif.csv").write_text("element,parent,Description\nAll WIF,,\nWIF 1,All WIF,first\nWIF 2,All WIF,second\n")
    version = {"name": "Scenario", "hierarchies": {"Main": ["All Scenarios", "  Base", "  Upside"]},
               "attributes": {"Note": {"kind": "text"}}}
    calls = [("create_sandbox", {"name": "s"}), ("save_rule", {"sandbox": "sb1", "cube": "Payroll", "rule": RULE}),
             ("write_cells", {"sandbox": "sb1", "cube": "Payroll", "cells": [{"cell": FTE[0], "value": "5"}]}),
             ("commit_sandbox", {"sandbox": "sb1"}),
             # a new dimension with an attribute, in a sandbox, its values written there
             ("create_sandbox", {"name": "t"}),
             ("add_dimension", {"sandbox": "sb2", "dimension": version}),
             ("write_cells", {"sandbox": "sb2", "cube": "#_Scenario", "cells": [{"cell": {"Scenario": "Base", "#_Scenario_": "Note"}, "value": "the plan"}]}),
             ("commit_sandbox", {"sandbox": "sb2"}),
             ("read_cells", {"cube": "#_Scenario", "cells": [{"Scenario": "Base", "#_Scenario_": "Note"}]}),
             # and one load_dimension makes, with its values
             ("load_dimension", {"dimension": "Version (WIF)", "file": "wif.csv"}),
             ("read_cells", {"cube": "#_Version (WIF)", "cells": [{"Version (WIF)": "WIF 2", "#_Version (WIF)_": "Description"}]}),
             ("read_cells", {"cube": "Payroll", "cells": FTE})]
    check_parity(binary, d, calls, guard=False)
