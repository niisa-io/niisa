# SPDX-License-Identifier: AGPL-3.0-only
"""copy_slice (stage plan 8a.5d): copy one slice's number inputs onto another (a month, a
version, an entity), times a factor, in a sandbox or directly. The reference first, then the Rust
server against it, call for call."""

from __future__ import annotations

import copy
import random
from decimal import Decimal

from test_agent_speed_8a5c import as_batch, call, server
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import F, model_dir
from test_rust_server import check_parity

LOCAL = {"Measure": "Local Amt"}


def grid(srv, time, sandbox=None, entity="AU01"):
    """Local Amt inputs by account and department for one month, as a dict."""
    args = {"cube": "Finance", "rows": {"dimension": "Account", "subset": "#_Leaves"}, "columns": {"dimension": "Department", "subset": "#_Leaves"},
            "filter": {"Entity": entity, "Time": time, "Scenario": "Actual", "Currency": "AUD" if entity == "AU01" else "NZD", **LOCAL},
            "limit": 100, **({"sandbox": sandbox} if sandbox else {})}
    out, err = call(srv, "read_slice", args)
    assert not err, out
    return {(r["row"], col): v for r in out["rows"] for col, v in zip(out["columns"], r["values"]) if v is not None}


def test_copy_a_month_onto_another(tmp_path):
    srv = server(tmp_path)
    jan = grid(srv, "Jan")
    sb = call(srv, "create_sandbox", {"name": "c"})[0]["sandbox"]
    out, err = call(srv, "copy_slice", {"sandbox": sb, "cube": "Finance", "source": {"Time": "Jan"}, "target": {"Time": "Feb"},
                                        "filter": {"Measure": "Local Amt"}})
    assert not err, out
    assert out["source"] == {"Time": "Jan"} and out["target"] == {"Time": "Feb"} and out["mode"] == "set"
    assert grid(srv, "Feb", sb) == jan
    assert grid(srv, "Feb") != jan  # the base is untouched until commit
    out, err = call(srv, "copy_slice", {"sandbox": sb, "cube": "Finance", "source": {"Time": "Jan"}, "target": {"Time": "Feb"},
                                        "filter": {"Measure": "Local Amt", "Entity": "AU01"}, "factor": "1.1", "mode": "add"})
    assert not err and out["factor"] == "1.1" and out["filter"] == {"Entity": "AU01", "Measure": "Local Amt"}
    feb = grid(srv, "Feb", sb)
    money = [k for k in jan if k[0] in ("Sales", "Services", "Materials", "Salaries", "Shared Services Pool")]
    assert money and {k: Decimal(feb[k]) for k in money} == {k: (Decimal(jan[k]) * Decimal("2.1")).quantize(Decimal("0.01")) for k in money}


def test_copy_directly_commits_and_set_clears_what_the_source_lacks(tmp_path):
    srv = server(tmp_path)
    call(srv, "write_cells", {"cube": "Finance", "cells": [{"cell": {**F, "Account": "Materials", "Time": "Feb", **LOCAL}, "value": "77"}]})
    assert ("Materials", "Ops") in grid(srv, "Feb")
    jan = grid(srv, "Jan")
    out, err = call(srv, "copy_slice", {"cube": "Finance", "source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "filter": LOCAL})
    assert not err and out["committed_version"] == 2 and out["cells_changed"] > 0
    assert grid(srv, "Feb") == jan  # Feb's own Materials input, absent in Jan, is cleared


def test_copy_refusals(tmp_path):
    srv = server(tmp_path)
    sb = call(srv, "create_sandbox", {})[0]["sandbox"]
    base = {"sandbox": sb, "cube": "Finance"}
    for args, words in [({"source": {"Time": "Jan"}, "target": {"Entity": "NZ01"}}, "same dimensions"),
                        ({"source": {"Time": "Jan"}, "target": {"Time": "FY"}}, "outlines differ"),
                        ({"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "filter": {"Time": "Jan"}}, "cannot also be in filter"),
                        ({"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "factor": "x"}, "not a number"),
                        ({"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "mode": "scale"}, "Unknown mode"),
                        ({"source": {}, "target": {}}, "needs source and target"),
                        ({"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "filter": {"Entity": "NZ01", "Currency": "AUD"}}, "no number inputs"),
                        ({"source": {"Measure": "Local Amt"}, "target": {"Measure": "Reporting Amt"}}, "calculated by rule")]:
        out, err = call(srv, "copy_slice", {**base, **args})
        assert err and words in out["problem"], (args, out)


# ----- the Rust server against the reference -----------------------------------------------------

def scripted():
    c = [("create_sandbox", {"name": "c"})]
    cp = lambda **a: ("copy_slice", {"cube": "Finance", **a})  # noqa: E731
    c += [cp(sandbox="c", source={"Time": "Jan"}, target={"Time": "Feb"}, filter=LOCAL),
          cp(sandbox="c", source={"Time": "Jan"}, target={"Time": "Feb"}, filter={**LOCAL, "Entity": "AU01"}, factor="1.1", mode="add"),
          cp(sandbox="c", source={"Time": "Feb"}, target={"Time": "Jan"}, filter={**LOCAL, "Entity": "NZ01"}, factor=0.5, op_id="half"),
          cp(sandbox="c", source={"Time": "Feb"}, target={"Time": "Jan"}, filter={**LOCAL, "Entity": "NZ01"}, factor=0.5, op_id="half"),
          cp(sandbox="c", source={"Department": "Ops"}, target={"Department": "Corporate"}, filter={**LOCAL, "Account": "Salaries"}),
          cp(sandbox="c", source={"Time": "Jan", "Department": "Sales Dept"}, target={"Time": "Feb", "Department": "Ops"}, factor="-1"),
          ("diff_sandbox", {"sandbox": "c"}), ("commit_sandbox", {"sandbox": "c"}),
          cp(source={"Time": "Feb"}, target={"Time": "Jan"}, filter={**LOCAL, "Account": "Sales"}, op_id="d1"),
          cp(source={"Time": "Feb"}, target={"Time": "Jan"}, filter={**LOCAL, "Account": "Sales"}, op_id="d1"),
          ("read_slice", {"cube": "Finance", "rows": {"dimension": "Account", "subset": "#_Leaves"}, "columns": {"dimension": "Time", "subset": "#_Leaves"},
                          "filter": {"Entity": "AU01", "Department": "All Departments", "Currency": "AUD", **LOCAL}}),
          ("explain_cell", {"cube": "Finance", "cell": {**F, "Account": "Sales", "Department": "Sales Dept", **LOCAL}})]
    # Refusals.
    c += [("create_sandbox", {"name": "r"})]
    for a in [{"source": {"Time": "Jan"}, "target": {"Entity": "NZ01"}}, {"source": {"Time": "Jan"}, "target": {"Time": "FY"}},
              {"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "filter": {"Time": "Jan"}}, {"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "factor": "x"},
              {"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "factor": "Infinity"},
              {"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "mode": "scale"}, {"source": {}, "target": {}}, {"source": "Jan", "target": "Feb"},
              {"source": {"Time": "Jan"}, "target": {"Time": "Feb"}, "filter": {"Entity": "NZ01", "Currency": "AUD"}},
              {"source": {"Measure": "Local Amt"}, "target": {"Measure": "Reporting Amt"}}, {"source": {"Nope": "Jan"}, "target": {"Nope": "Feb"}},
              {"source": {"Time": "Nope"}, "target": {"Time": "Feb"}}]:
        c.append(cp(sandbox="r", **a))
    c += [("copy_slice", {"sandbox": "r", "source": {"Time": "Jan"}, "target": {"Time": "Feb"}}),
          ("copy_slice", {"sandbox": "r", "cube": "Nope", "source": {"Time": "Jan"}, "target": {"Time": "Feb"}}),
          ("copy_slice", {"sandbox": "nope", "cube": "Finance", "source": {"Time": "Jan"}, "target": {"Time": "Feb"}})]
    # In a sandbox with structure changes; in a batch.
    c += [("create_sandbox", {"name": "s"}),
          ("add_elements", {"sandbox": "s", "dimension": "Entity", "elements": ["AU02"], "under": "Group", "after": "AU01"}),
          cp(sandbox="s", source={"Entity": "AU01"}, target={"Entity": "AU02"}, factor="2"),
          ("read_slice", {"cube": "Finance", "sandbox": "s", "rows": {"dimension": "Account", "parent": "Revenue"}, "columns": {"dimension": "Entity", "parent": "Group"},
                          "filter": {"Scenario": "Actual", "Currency": "AUD", "Time": "FY", "Department": "All Departments", **LOCAL}}),
          as_batch([("create_sandbox", {"name": "b"}), cp(sandbox="b", source={"Time": "Jan"}, target={"Time": "Feb"}, filter=LOCAL, factor="1.05"),
                    ("commit_sandbox", {"sandbox": "b"})])]
    return c


def test_copy_slice_matches_reference(binary, tmp_path):
    check_parity(binary, model_dir(tmp_path), scripted(), guard=False)


def random_copies(rng, n):
    dims = {"Time": ["Jan", "Feb"], "Entity": ["AU01", "NZ01"], "Department": ["Sales Dept", "Ops", "Corporate"],
            "Account": ["Sales", "Services", "Materials", "Salaries"]}
    calls, name = [("create_sandbox", {"name": "r0"})], "r0"
    for i in range(n):
        d = rng.choice(list(dims))
        a, b = rng.choice(dims[d]), rng.choice(dims[d])
        others = [x for x in dims if x != d]
        flt = {x: rng.choice(dims[x]) for x in rng.sample(others, rng.choice([0, 0, 1]))}
        flt["Measure"] = "Local Amt"
        args = {"cube": "Finance", "source": {d: a}, "target": {d: b}, "filter": flt, "mode": rng.choice(["set", "add"])}
        if rng.random() < 0.5:
            args["factor"] = rng.choice(["1.1", "0.5", "-1", "2", "1.005", "0"])
        if rng.random() < 0.8:
            args["sandbox"] = name
        calls.append(("copy_slice", args))
        if rng.random() < 0.2:
            calls.append(("diff_sandbox", {"sandbox": name}))
        if rng.random() < 0.1:
            calls.append(("commit_sandbox", {"sandbox": name}))
            name = f"r{i + 1}"
            calls.append(("create_sandbox", {"name": name}))
    return [(t, copy.deepcopy(x)) for t, x in calls]


def test_random_copies_match_reference(binary, tmp_path):
    for seed in (1, 2):
        check_parity(binary, model_dir(tmp_path / str(seed)), random_copies(random.Random(seed), 60), guard=False)
