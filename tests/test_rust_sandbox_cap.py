# SPDX-License-Identifier: AGPL-3.0-only
"""The sandbox cell limit (NIISA_SANDBOX_MAX_CELLS): a sandbox write that would make the
sandbox hold more changed cells than the limit, the cells rules recalculate included, is
stopped and changes nothing (Dec 5: one spread of 425,520 cells changed 4.58M through an
allocation rule)."""

from __future__ import annotations

import os

from test_rust_crash_only import Calls, engine_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer
from test_rust_socket import CELL

REPORTING = dict(CELL, Measure="Reporting Amt")


def server(binary, engine, limit):  # noqa: F811
    return RustServer(binary, engine, durable=True, env=dict(os.environ, NIISA_SANDBOX_MAX_CELLS=str(limit)))


def write(c, cell, value, sandbox="sb"):
    return c.raw("write_cells", {"sandbox": sandbox, "cube": "Finance", "cells": [{"cell": cell, "value": value}]})


def cells(c, sandbox="sb"):
    return [x["value"] for x in c.ok("read_cells", {"cube": "Finance", "cells": [CELL, REPORTING], "sandbox": sandbox})["cells"]]


def test_a_write_over_the_limit_is_refused_and_changes_nothing(binary, tmp_path):  # noqa: F811
    s = server(binary, engine_dir(binary, tmp_path), 1)  # one input sets off one rule cell: 2 cells
    c = Calls(s)
    c.ok("create_sandbox", {"name": "sb"})
    before = cells(c)
    body, err = write(c, CELL, 123)
    assert err and body["error"] == "BudgetError", body
    assert "more than 1 changed cells (it held 2 when it was stopped)" in body["problem"]
    assert "NIISA_SANDBOX_MAX_CELLS" in body["suggestion"]
    assert cells(c) == before
    assert c.ok("diff_sandbox", {"sandbox": "sb"}).get("changes", []) == []
    c.ok("write_cells", {"cube": "Finance", "cells": [{"cell": CELL, "value": 7}]})  # the model itself has no limit
    assert float(c.ok("read_cells", {"cube": "Finance", "cells": [CELL]})["cells"][0]["value"]) == 7
    s.close()


def test_the_same_write_passes_at_the_limit_and_by_default(binary, tmp_path):  # noqa: F811
    e = engine_dir(binary, tmp_path)
    for env in ({"NIISA_SANDBOX_MAX_CELLS": "2"}, {"NIISA_SANDBOX_MAX_CELLS": "0"}, {}):
        s = RustServer(binary, e, durable=True, env={**{k: v for k, v in os.environ.items() if k != "NIISA_SANDBOX_MAX_CELLS"}, **env})
        c = Calls(s)
        name = "sb" + "".join(env.values())
        c.ok("create_sandbox", {"name": name})
        body, err = write(c, CELL, 123, name)
        assert not err, (env, body)
        assert float(cells(c, name)[0]) == 123
        s.close()


def test_a_sandbox_a_refresh_takes_past_the_limit_may_still_change_its_own_cells(binary, tmp_path):  # noqa: F811
    s = server(binary, engine_dir(binary, tmp_path), 2)
    c = Calls(s)
    c.ok("create_sandbox", {"name": "sb"})
    assert not write(c, CELL, 123)[1]  # 2 cells
    # A rule committed to the model reads the sandbox's input too: refreshed, the sandbox holds 3.
    c.ok("create_sandbox", {"name": "rules"})
    c.ok("save_rule", {"sandbox": "rules", "cube": "Finance", "rule": "rule twice at leaf_only: [Reporting Amt, Account:Headcount] = [Local Amt, Account:Sales] * 2"})
    c.ok("commit_sandbox", {"sandbox": "rules"})
    headcount = dict(REPORTING, Account="Headcount")
    c.ok("refresh_sandbox", {"sandbox": "sb"})  # work already accepted: never stopped
    assert float(c.ok("read_cells", {"cube": "Finance", "cells": [headcount], "sandbox": "sb"})["cells"][0]["value"]) == 246
    body, err = write(c, CELL, 456)  # the same 3 cells: no more than it held
    assert not err, body
    assert float(cells(c)[0]) == 456
    body, err = write(c, dict(CELL, Time="Feb"), 5)  # 3 more
    assert err and body["error"] == "BudgetError" and "more than 2 changed cells (it held" in body["problem"], body
    assert float(cells(c)[0]) == 456
    c.ok("commit_sandbox", {"sandbox": "sb"})  # commits are never stopped
    assert float(c.ok("read_cells", {"cube": "Finance", "cells": [headcount]})["cells"][0]["value"]) == 912
    s.close()
