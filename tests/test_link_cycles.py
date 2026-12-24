# SPDX-License-Identifier: AGPL-3.0-only
"""Models that read each other through links (rules.py check_models_cycles, the server's commit
check). Before, any link back to a model that read this one was refused, even with no loop in the
cells; now two models may read each other, and only rules that read each other round in a circle
through links are refused, at commit, naming the rules. On the 4b.5 example: Gearshop's wages read
HR's Gross Salary through Payroll Link; HR reads Gearshop back through a link "Back"."""

from __future__ import annotations

from niisa_ref import Model
from niisa_ref.api import Api
from niisa_ref.mcp_server import Server
from test_links_4b5 import gearshop_doc, call, hr_data, hr_doc, wages
from test_rust_engine import binary  # noqa: F401 (a fixture)


def back_link(pin):
    return {"name": "Back", "model": "Gearshop", "cube": "P_L", "pins": {"Profit_Loss": pin, "Client": "All Clients"},
            "map": {"Version": "Versions"}}


def gearshop_with_revenue():
    """Gearshop with Revenue typed for Budget 2026 Jul (the cell HR reads back)."""
    m = Model.from_dict(gearshop_doc())
    cube = m.cubes["P_L"]
    return Api(m, {"P_L": {cube.coord({"Versions": "Budget", "Years": "2026", "Months": "Jul", "Client": "10 Best Bike Seller AG",
                                        "Profit_Loss": "Revenue"}): "50000"}})


def servers(hr=None):
    hr = Model.from_dict(hr or hr_doc())
    return Server(models={"HR": Api(hr, hr_data(hr)), "Gearshop": gearshop_with_revenue()})


def add_back(s, pin, rule):
    """In an HR sandbox: the link Back (Gearshop's P_L at pin) and a rule reading it; the commit's answer."""
    sb, err = call(s, "create_sandbox", model="HR")
    assert not err, sb
    out, err = call(s, "save_link", model="HR", sandbox=sb["sandbox"], link=back_link(pin))
    assert not err, out
    out, err = call(s, "save_rule", model="HR", sandbox=sb["sandbox"], cube="Payroll", rule=rule)
    assert not err, out
    return call(s, "commit_sandbox", model="HR", sandbox=sb["sandbox"])


def test_models_may_read_each_other_when_no_rule_loops():
    hr = hr_doc()
    hr["dimensions"][4]["elements"].append("Bike Revenue")
    s = servers(hr)
    out, err = add_back(s, "Revenue", "rule bikes for leaves: [Bike Revenue, Employee:E1, Cost Centre:CC1] = Back![]")
    assert not err, out
    # HR now reads Gearshop's revenue while Gearshop reads HR's salaries, both filled
    got, _ = call(s, "read_cells", model="HR", cube="Payroll", cells=[
        {"Version": "Budget", "Month": "Jul-26", "Employee": "E1", "Cost Centre": "CC1", "Payroll Measure": "Bike Revenue"}])
    assert got["cells"][0]["value"] == "50000.00"
    assert wages(s) == ["11000.00", "8000.00", None, "19000.00", "19000.00"]


def test_a_rule_reading_what_it_feeds_through_links_is_refused_at_commit():
    s = servers()
    # Gross Salary feeds Gearshop's wages (Payroll Link); reading Gearshop's wages back into Gross Salary loops
    out, err = add_back(s, "Wages and salaries", 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![]')
    assert err
    assert out["problem"].startswith("Rules in models Gearshop, HR read each other through links in a cycle: "
                                     "HR::Payroll: gross -> Gearshop::P_L: wages -> HR::Payroll: gross. ")
    # each step says what it reads and where that meets the next rule's cells; the link's pinned total is named
    assert ("'HR::Payroll: gross' reads Back![] through link 'Back' from Gearshop::P_L, which includes cells that 'Gearshop::P_L: wages' "
            "calculates (P_L: Client:No Client, Profit_Loss:Wages and salaries); the link pins Client:All Clients, a total that includes No Client.") in out["problem"]
    assert out["suggestion"].startswith("To fix it: (1) pin the link's Client to the other parts of All Clients instead (10 Best Bike Seller AG)")
    assert wages(s) == ["11000.00", "8000.00", None, "19000.00", "19000.00"]  # nothing committed


def test_the_same_rule_reading_another_account_is_allowed():
    s = servers()
    out, err = add_back(s, "Revenue", 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![] * 0')
    assert not err, out


def test_models_linked_both_ways_on_disk_start():
    hr = hr_doc()
    hr["links"] = [back_link("Revenue")]
    s = servers(hr)
    assert wages(s) == ["11000.00", "8000.00", None, "19000.00", "19000.00"]


def test_rust_matches_reference(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import FTE, fte, folder
    from test_rust_links_4b5 import wages as wages_call
    root, py = folder(tmp_path)
    revenue = {"cell": {"Versions": "Budget", "Years": "2026", "Months": "Jul", "Client": "10 Best Bike Seller AG", "Profit_Loss": "Revenue"}, "value": "50000"}
    loop = 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![]'
    calls = [("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
             ("write_cells", {"model": "Gearshop", "cube": "P_L", "cells": [revenue]}),
             # a loop through links: refused at commit, nothing committed
             ("create_sandbox", {"model": "HR", "name": "h"}),
             ("save_link", {"model": "HR", "sandbox": "h", "link": back_link("Wages and salaries")}),
             ("save_rule", {"model": "HR", "sandbox": "h", "cube": "Payroll", "rule": loop}),
             ("commit_sandbox", {"model": "HR", "sandbox": "h"}),
             ("discard_sandbox", {"model": "HR", "sandbox": "h"}),
             wages_call(),
             # reading another account back is no loop: committed, and both models fill
             ("create_sandbox", {"model": "HR", "name": "g"}),
             ("save_link", {"model": "HR", "sandbox": "g", "link": back_link("Revenue")}),
             ("save_rule", {"model": "HR", "sandbox": "g", "cube": "Payroll", "rule": loop + " * 0"}),
             ("commit_sandbox", {"model": "HR", "sandbox": "g"}),
             ("read_cells", {"model": "HR", "cube": "Back", "cells": [{"Version": "Budget"}]}),
             wages_call(),
             ("write_cells", {"model": "Gearshop", "cube": "P_L", "cells": [{**revenue, "value": "60000"}]}),
             ("read_cells", {"model": "HR", "cube": "Back", "cells": [{"Version": "Budget"}]}),
             wages_call()]
    rust_server = FolderServer(binary, root)
    try:
        compare(py, rust_server, calls)
    finally:
        rust_server.close()


def test_two_sandboxes_fine_alone_but_looping_together():
    """HR's Gross Salary reads Gearshop's Revenue back (no loop: Revenue is typed). A Gearshop sandbox
    making Revenue a rule over Payroll Link is no loop alone either; committed after HR's, the
    second commit closes the circle and is refused."""
    s = servers()
    sb, _ = call(s, "create_sandbox", model="Gearshop")
    out, err = call(s, "save_rule", model="Gearshop", sandbox=sb["sandbox"], cube="P_L",
                    rule="rule rev for leaves: [Revenue, Client:No Client] = Payroll Link![]")
    assert not err, out
    out, err = add_back(s, "Revenue", 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![] * 0')
    assert not err, out
    out, err = call(s, "commit_sandbox", model="Gearshop", sandbox=sb["sandbox"])
    assert err and "read each other through links in a cycle" in out["problem"], out


def test_replacing_a_link_that_a_rule_reads_can_close_a_loop():
    """A link already read by a rule, saved again with other pins: checked at commit like a new rule."""
    s = servers()
    out, err = add_back(s, "Revenue", 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![] * 0')
    assert not err, out
    sb, _ = call(s, "create_sandbox", model="HR")
    out, err = call(s, "save_link", model="HR", sandbox=sb["sandbox"], link=back_link("Wages and salaries"))
    assert not err, out
    out, err = call(s, "commit_sandbox", model="HR", sandbox=sb["sandbox"])
    assert err and out["problem"].startswith("Rules in models Gearshop, HR read each other through links in a cycle"), out


def ops_doc(loop_back=False):
    """A third model, Ops: its Mirror cube reads Gearshop's wages through a link."""
    return {"format": 1, "name": "Ops",
            "dimensions": [{"name": "Version", "elements": ["Actual", "Budget", "Forecast"]},
                           {"name": "Item", "elements": ["Wages", "Other"]}],
            "cubes": [{"name": "Mirror", "dimensions": ["Version", "Item"],
                       "rules": ["rule mirror for leaves: [Item:Wages] = Gearshop Wages![]"]}],
            "links": [{"name": "Gearshop Wages", "model": "Gearshop", "cube": "P_L",
                       "pins": {"Profit_Loss": "Wages and salaries", "Client": "All Clients"}, "map": {"Version": "Versions"}}]}


def three():
    hr = Model.from_dict(hr_doc())
    return Server(models={"HR": Api(hr, hr_data(hr)), "Gearshop": gearshop_with_revenue(), "Ops": Api(Model.from_dict(ops_doc()), {})})


def test_a_loop_through_three_models_is_refused():
    """HR -> Gearshop (Payroll Link) -> Ops (Gearshop Wages) -> HR (From Ops): refused, naming all three."""
    s = three()
    sb, _ = call(s, "create_sandbox", model="HR")
    out, err = call(s, "save_link", model="HR", sandbox=sb["sandbox"],
                    link={"name": "From Ops", "model": "Ops", "cube": "Mirror", "pins": {"Item": "Wages"}, "map": {"Version": "Version"}})
    assert not err, out
    out, err = call(s, "save_rule", model="HR", sandbox=sb["sandbox"], cube="Payroll",
                    rule='rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + From Ops![]')
    assert not err, out
    out, err = call(s, "commit_sandbox", model="HR", sandbox=sb["sandbox"])
    assert err and out["problem"].startswith("Rules in models Gearshop, HR, Ops read each other through links in a cycle: "
                                             "HR::Payroll: gross -> Ops::Mirror: mirror -> Gearshop::P_L: wages -> HR::Payroll: gross. "), out
    # reading Ops' other item is no loop
    out, err = call(s, "save_link", model="HR", sandbox=sb["sandbox"],
                    link={"name": "From Ops", "model": "Ops", "cube": "Mirror", "pins": {"Item": "Other"}, "map": {"Version": "Version"}})
    out, err = call(s, "commit_sandbox", model="HR", sandbox=sb["sandbox"])
    assert not err, out


def test_a_loop_already_on_disk_still_starts():
    """Models saved with a loop (a hand-edited document, a restored or copied model) still load:
    the fills stop after their cap and say so, and the server answers."""
    import io
    hr = hr_doc()
    hr["links"] = [back_link("Wages and salaries")]
    hr["cubes"][0]["rules"] = ['rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![]']
    hrm = Model.from_dict(hr)
    log = io.StringIO()
    s = Server(models={"HR": Api(hrm, hr_data(hrm)), "Gearshop": gearshop_with_revenue()}, log=log)
    s.log = log
    s.fill_links()  # a later fill, after any change, with the log in place
    out, err = call(s, "describe_model", model="HR")
    assert not err


def write_folder(tmp_path, docs):
    import json
    from niisa_ref.export import export_dir
    root = tmp_path / "models"
    for name, doc in docs.items():
        (root / name).mkdir(parents=True)
        (root / name / "model.json").write_text(json.dumps(doc))
        export_dir(root / name, root / name / "engine")
    return root


def test_rust_three_models_match_reference(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import FTE, fte
    root = write_folder(tmp_path, {"gearshop": gearshop_doc(), "hr": hr_doc(), "ops": ops_doc()})
    py = Server(models={"Gearshop": Api(Model.from_dict(gearshop_doc()), {}), "HR": Api(Model.from_dict(hr_doc()), {}),
                        "Ops": Api(Model.from_dict(ops_doc()), {})}, folder=True)
    link = {"name": "From Ops", "model": "Ops", "cube": "Mirror", "pins": {"Item": "Wages"}, "map": {"Version": "Version"}}
    calls = [("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte(*f) for f in FTE]}),
             ("read_cells", {"model": "Ops", "cube": "Mirror", "cells": [{"Version": "Budget", "Item": "Wages"}]}),
             ("create_sandbox", {"model": "HR", "name": "h"}),
             ("save_link", {"model": "HR", "sandbox": "h", "link": link}),
             ("save_rule", {"model": "HR", "sandbox": "h", "cube": "Payroll",
                            "rule": 'rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + From Ops![]'}),
             ("commit_sandbox", {"model": "HR", "sandbox": "h"}),
             ("save_link", {"model": "HR", "sandbox": "h", "link": {**link, "pins": {"Item": "Other"}}}),
             ("commit_sandbox", {"model": "HR", "sandbox": "h"}),
             ("read_cells", {"model": "Ops", "cube": "Mirror", "cells": [{"Version": "Budget", "Item": "Wages"}]})]
    rust_server = FolderServer(binary, root)
    try:
        compare(py, rust_server, calls)
    finally:
        rust_server.close()


def test_rust_starts_with_a_loop_on_disk(binary, tmp_path):  # noqa: F811
    import json
    import subprocess
    hr = hr_doc()
    hr["links"] = [back_link("Wages and salaries")]
    hr["cubes"][0]["rules"] = ['rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![]']
    root = write_folder(tmp_path, {"gearshop": gearshop_doc(), "hr": hr})
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "describe_model", "arguments": {"model": "HR"}}}]
    out = subprocess.run([str(binary), "serve", str(root), "--models", "--memory-only", "--log-dir", str(tmp_path / "logs")],
                         input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True, timeout=60)
    answers = [json.loads(line) for line in out.stdout.splitlines() if line.strip()]
    assert any(a.get("id") == 2 and a["result"]["isError"] is False for a in answers), out.stderr[-2000:]


def sales_gearshop():
    """Gearshop with a Sales total over Revenue."""
    d = gearshop_doc()
    d["dimensions"][4]["hierarchies"]["P&L"] = ["Net income", "  Sales", "    Revenue", "  -Wages and salaries"]
    return d


def load_calls():
    """HR reads Gearshop's Sales back into Gross Salary (no loop: Sales holds typed Revenue only).
    Then a dimension load in Gearshop moves Wages and salaries under Sales: Sales would include the
    wages that Gross Salary feeds, a loop made by a load that commits on its own."""
    hr = lambda tool, **a: (tool, {"model": "HR", **a})  # noqa: E731
    return [hr("create_sandbox", name="h"),
            hr("save_link", sandbox="h", link=back_link("Sales")),
            hr("save_rule", sandbox="h", cube="Payroll", rule='rule gross for leaves: [Gross Salary] = [FTE] * attr(Employee, "Monthly Salary") + Back![]'),
            hr("commit_sandbox", sandbox="h"),
            ("load_dimension", {"model": "Gearshop", "dimension": "Profit_Loss", "move": True,
                                "rows": [{"element": "Wages and salaries", "parent": "Sales"}]}),
            ("describe_model", {"model": "Gearshop", "cube": "P_L"})]


def test_a_dimension_load_that_makes_a_loop_is_refused():
    hr = Model.from_dict(hr_doc())
    s = Server(models={"HR": Api(hr, hr_data(hr)), "Gearshop": Api(Model.from_dict(sales_gearshop()), {})})
    outs = [call(s, tool, **args) for tool, args in load_calls()]
    assert not outs[3][1], outs[3]
    out, err = outs[4]
    assert err and out["problem"].startswith("Rules in models Gearshop, HR read each other through links in a cycle: "), out
    assert ("the link pins Client:All Clients, a total that includes No Client, and Profit_Loss:Sales, a total that includes Wages and salaries") in out["problem"], out


def test_rust_dimension_load_matches_reference(binary, tmp_path):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    root = write_folder(tmp_path, {"gearshop": sales_gearshop(), "hr": hr_doc()})
    py = Server(models={"Gearshop": Api(Model.from_dict(sales_gearshop()), {}), "HR": Api(Model.from_dict(hr_doc()), {})}, folder=True)
    rust_server = FolderServer(binary, root)
    try:
        compare(py, rust_server, load_calls())
    finally:
        rust_server.close()
