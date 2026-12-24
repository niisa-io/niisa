# SPDX-License-Identifier: AGPL-3.0-only
"""A rule with a stet branch keeps typed inputs only where it stets. Before, any rule that could
stet was let over typed inputs, so where its other branch calculated, the inputs were hidden
without a word (the user's P&L FX rule hid a cost centre's Budget in AUD). Now those cells are
refused like any rule over inputs, unless the rule reads them itself with input()."""

from __future__ import annotations

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)

REVENUE = {"Versions": "Budget", "Years": "2026", "Months": "Jul", "Client": "10 Best Bike Seller AG", "Profit_Loss": "Revenue"}


def calls(rule):
    bk = lambda tool, **a: (tool, {"model": "Gearshop", **a})  # noqa: E731
    return [bk("write_cells", cube="P_L", cells=[{"cell": REVENUE, "value": "50000"}]),
            bk("create_sandbox", name="s"),
            bk("save_rule", sandbox="s", cube="P_L", rule=rule),
            bk("commit_sandbox", sandbox="s"),
            bk("read_cells", cube="P_L", cells=[REVENUE])]


CASES = [
    # calculates over the typed revenue: refused, naming the cell
    ('rule r for leaves: [Revenue] = if(Client = "No Client", stet, 5)', True),
    # stets exactly there: allowed, the input stays
    ('rule r for leaves: [Revenue] = if(Client = "10 Best Bike Seller AG", stet, 5)', False),
    # reads the typed value itself: allowed
    ('rule r for leaves: [Revenue] = if(Client = "No Client", stet, input([Revenue]) * 2)', False),
]


@pytest.mark.parametrize("rule,refused", CASES)
def test_reference(rule, refused):
    from test_rust_links_4b5 import folder
    from test_models_8a6b import py_handle
    import json
    _, py = folder(__import__("pathlib").Path(__import__("tempfile").mkdtemp()))
    outs = []
    for i, (tool, args) in enumerate(calls(rule), start=2):
        r = py_handle(py, {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        outs.append((json.loads(r["result"]["content"][0]["text"]), r["result"]["isError"]))
    saved, err = outs[2]
    if refused:
        assert err and saved["problem"] == "The rules would calculate 1 cell that hold inputs." and "10 Best Bike Seller AG" in saved["valid_options"][0]
    else:
        assert not err, saved
        kept = "100000.00" if "input(" in rule else "50000.00"  # stetted: the typed value; read by input(): doubled
        assert outs[4][0]["cells"][0]["value"] == kept


@pytest.mark.parametrize("rule,refused", CASES)
def test_rust_matches_reference(binary, tmp_path, rule, refused):  # noqa: F811
    from test_models_8a6b import FolderServer, compare
    from test_rust_links_4b5 import folder
    root, py = folder(tmp_path)
    rust = FolderServer(binary, root)
    try:
        compare(py, rust, calls(rule))
    finally:
        rust.close()
