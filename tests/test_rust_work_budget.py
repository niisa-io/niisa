# SPDX-License-Identifier: AGPL-3.0-only
"""The work budget (docs/roadmap.md, Order item 0.2): a call that starts new work is stopped
past NIISA_CALL_BUDGET_S and changes nothing; commits are never stopped partway."""

from __future__ import annotations

import os

from test_rust_crash_only import Calls, engine_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer
from test_rust_socket import CELL

REPORTING = dict(CELL, Measure="Reporting Amt")
TINY = "0.000001"  # past at once: the first check stops the work


def server(binary, tmp_path, budget=TINY):  # noqa: F811
    return RustServer(binary, engine_dir(binary, tmp_path), durable=True, env=dict(os.environ, NIISA_CALL_BUDGET_S=budget))


def cells(c, sandbox=None):
    args = {"cube": "Finance", "cells": [CELL, REPORTING], **({"sandbox": sandbox} if sandbox else {})}
    return [x["value"] for x in c.ok("read_cells", args)["cells"]]


def test_a_write_over_budget_is_refused_and_put_back(binary, tmp_path):  # noqa: F811
    s = server(binary, tmp_path)
    c = Calls(s)
    base = cells(c)
    write = {"cube": "Finance", "cells": [{"cell": CELL, "value": 123}]}
    body, err = c.raw("write_cells", write)
    assert err and body["error"] == "BudgetError", body
    assert cells(c) == base
    c.ok("create_sandbox", {"name": "sb"})
    body, err = c.raw("write_cells", {**write, "sandbox": "sb"})
    assert err and body["error"] == "BudgetError", body
    assert cells(c, "sb") == base
    assert c.ok("diff_sandbox", {"sandbox": "sb"}).get("changes", []) == []
    s.close()


def test_a_rule_over_budget_is_refused_and_the_sandbox_kept(binary, tmp_path):  # noqa: F811
    s = server(binary, tmp_path)
    c = Calls(s)
    c.ok("create_sandbox", {"name": "sb"})
    base = cells(c, "sb")
    body, err = c.raw("save_rule", {"sandbox": "sb", "cube": "Finance", "rule": "rule twice at leaf_only: [Reporting Amt, Account:Salaries] = [Local Amt] * 2"})
    assert err and body["error"] == "BudgetError", body
    assert "models_reopened" not in body
    assert cells(c, "sb") == base
    assert "twice" not in str(c.ok("describe_model", {"sandbox": "sb"}))
    c.ok("commit_sandbox", {"sandbox": "sb"})  # commits are never stopped
    s.close()


def test_the_same_calls_pass_with_the_default_budget(binary, tmp_path):  # noqa: F811
    s = RustServer(binary, engine_dir(binary, tmp_path), durable=True)
    c = Calls(s)
    salaries = dict(CELL, Account="Salaries")
    c.ok("write_cells", {"cube": "Finance", "cells": [{"cell": salaries, "value": 123}]})
    c.ok("create_sandbox", {"name": "sb"})
    c.ok("save_rule", {"sandbox": "sb", "cube": "Finance", "rule": "rule twice at leaf_only: [Reporting Amt, Account:Salaries] = [Local Amt] * 2"})
    c.ok("commit_sandbox", {"sandbox": "sb"})
    assert "twice" in str(c.ok("describe_model", {}))
    assert float(c.ok("read_cells", {"cube": "Finance", "cells": [salaries]})["cells"][0]["value"]) == 123
    s.close()
