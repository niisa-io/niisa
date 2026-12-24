# SPDX-License-Identifier: AGPL-3.0-only
"""Agent speed (stage plan 8a.5c): batch, shorter cell lists ('fixed'), and commit_sandbox
refreshing a sandbox the base moved under. The reference first (a batch answers as the same calls
made one by one), then the Rust server against it, call for call."""

from __future__ import annotations

import copy
import json
import random

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import F, cells, model_dir, read
from test_rust_server import check_parity
from niisa_ref import mcp_server
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir


def write(sb, account, value, measure="Local Amt", **at):
    return ("write_cells", {"cube": "Finance", "cells": [{"cell": cells(account, measure, **at)[0], "value": value}], **({"sandbox": sb} if sb else {})})


def server(tmp_path):
    model, data = load_model_dir(model_dir(tmp_path))
    return mcp_server.Server(Api(model, data))


def call(srv, tool, args):
    r = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})["result"]
    return json.loads(r["content"][0]["text"]), r["isError"]


def as_batch(calls):
    return ("batch", {"calls": [{"tool": t, "arguments": a} for t, a in calls]})


# ----- reference -------------------------------------------------------------------------------

def test_a_batch_answers_as_the_calls_made_one_by_one(tmp_path):
    calls = [("create_sandbox", {"name": "plan"}), write("plan", "Sales", "120"), write("plan", "Services", "80"),
             read("plan", "Revenue", "Local Amt"), ("diff_sandbox", {"sandbox": "plan"}), ("commit_sandbox", {"sandbox": "plan"}),
             read(None, "Revenue", "Local Amt"), write(None, "Salaries", "-5")]
    one = server(tmp_path / "one")
    alone = [call(one, t, a) for t, a in calls]
    together, is_error = call(server(tmp_path / "two"), *as_batch(calls))
    assert not is_error and together["completed"] == len(calls) and "not_run" not in together
    last = None
    for (tool, _), (answer, err), got in zip(calls, alone, together["results"]):
        assert not err and got["tool"] == tool
        if answer["context"] == last:  # a context the answer before gave is left out
            assert "context" not in got["result"]
            answer = {k: v for k, v in answer.items() if k != "context"}
        last = answer.get("context", last)
        assert got["result"] == answer


def test_a_batch_stops_at_the_first_refused_call(tmp_path):
    srv = server(tmp_path)
    answer, is_error = call(srv, *as_batch([("create_sandbox", {"name": "a"}), write("a", "Sales", "7"),
                                            write("a", "Nope", "1"), ("commit_sandbox", {"sandbox": "a"})]))
    assert is_error and answer["completed"] == 2 and answer["not_run"] == 1
    assert answer["results"][2]["error"]["error"] == "ModelError" and "Call 3 was refused" in answer["note"]
    assert call(srv, "diff_sandbox", {"sandbox": "a"})[0]["changed_inputs"] == 1  # the calls before it stay done
    for bad, problem in [({"tool": "batch", "arguments": {"calls": []}}, "names no tool niisa has: 'batch'"),
                         ({"tool": "read_cells", "args": {}}, "is not a"), ({"arguments": {}}, "has no tool name"), ("x", "is not a")]:
        answer, is_error = call(srv, "batch", {"calls": [bad]})
        assert is_error and problem in answer["results"][0]["error"]["problem"], answer
    assert "1 to 25 calls" in call(srv, "batch", {"calls": [("describe_model", {})] * 26})[0]["problem"]
    assert call(srv, "batch", {"calls": [], "x": 1})[0]["error"] == "ArgumentError"


def test_cell_lists_give_shared_dimensions_once(tmp_path):
    srv = server(tmp_path)
    answer, _ = call(srv, "read_cells", {"cube": "Finance", "cells": cells("Sales", "Local Amt") + cells("Services", "Local Amt")})
    assert list(answer) == ["context", "fixed", "cells"]
    assert answer["fixed"] == {**F, "Measure": "Local Amt"}
    assert [c["cell"] for c in answer["cells"]] == [{"Account": "Sales"}, {"Account": "Services"}]
    one, _ = call(srv, "read_cells", {"cube": "Finance", "cells": cells("Sales", "Local Amt")})
    assert "fixed" not in one and len(one["cells"][0]["cell"]) == 7  # one cell: as before
    drill, _ = call(srv, "drill_through", {"cube": "Finance", "cell": {"Account": "EBITDA", "Measure": "Local Amt"}})
    assert set(drill["fixed"]) == {"Scenario", "Measure"} and all("Measure" not in r["cell"] for r in drill["rows"])


def test_commit_refreshes_a_sandbox_the_base_moved_under(tmp_path):
    srv = server(tmp_path)
    for name in ("a", "b", "c"):
        call(srv, "create_sandbox", {"name": name})
    call(srv, *write("a", "Sales", "10"))
    call(srv, *write("b", "Services", "20"))
    call(srv, *write("c", "Sales", "30"))
    assert call(srv, "commit_sandbox", {"sandbox": "a"})[0]["version"] == 1
    done, is_error = call(srv, "commit_sandbox", {"sandbox": "b"})  # other cells: refreshed and committed
    assert not is_error and done["refreshed_from_version"] == 0 and done["version"] == 2
    refused, is_error = call(srv, "commit_sandbox", {"sandbox": "c"})  # the same cell: refreshed, not committed
    assert is_error and "Finance Entity=AU01" in refused["problem"] and "refreshed onto version 2" in refused["problem"]
    assert call(srv, "commit_sandbox", {"sandbox": "c", "keep_mine": True})[0]["version"] == 3  # now current: commits as it stands
    assert call(srv, *read(None, "Sales", "Local Amt"))[0]["cells"][0]["value"] == "30.00"


def test_spreads_share_what_they_have_in_common(tmp_path):
    srv = server(tmp_path)
    totals = [{"cell": {**F, "Account": a, "Measure": "Local Amt", "Time": "FY"}, "value": "1.1"} for a in ("Revenue", "COGS")]
    out, err = call(srv, "write_cells", {"sandbox": call(srv, "create_sandbox", {})[0]["sandbox"], "cube": "Finance",
                                         "spread": "proportional", "mode": "scale", "cells": totals})
    assert not err and out["spreads_same"] == {"value": "1.1", "method": "proportional", "mode": "scale",
                                               "cell": {**F, "Measure": "Local Amt", "Time": "FY"}}
    assert list(out).index("spreads_same") == list(out).index("spreads") - 1
    assert [set(e) for e in out["spreads"]] == [{"cell", "total_was", "leaf_cells", "new_cells", "cleared", "total_now"}] * 2
    one, _ = call(srv, "write_cells", {"cube": "Finance", "spread": "proportional", "mode": "scale", "cells": totals[:1]})
    assert "spreads_same" not in one and one["spreads"][0]["method"] == "proportional"


def test_describe_model_in_parts(tmp_path):
    srv = server(tmp_path)
    whole, _ = call(srv, "describe_model", {})
    fx, _ = call(srv, "describe_model", {"cube": "fx"})
    assert [c["name"] for c in fx["cubes"]] == ["FX"] and "conventions" not in fx
    assert [d["name"] for d in fx["dimensions"]] == [d["name"] for d in whole["dimensions"] if d["name"] in ("Currency", "Time", "FX Measure")]
    time, _ = call(srv, "describe_model", {"dimension": "Time"})
    assert [d["name"] for d in time["dimensions"]] == ["Time"] and {c["name"] for c in time["cubes"]} == {"Finance", "FX"}
    doc, _ = call(srv, "describe_model", {"document": True})
    assert list(doc) == ["context", "document", "model", "open_sandboxes", "note"]
    for args in ({"document": True, "cube": "FX"}, {"cube": "Nope"}, {"dimension": "Nope"}):
        assert call(srv, "describe_model", args)[1]


def test_structure_answers_leave_out_the_definition_sent(tmp_path):
    srv = server(tmp_path)
    sb = call(srv, "create_sandbox", {})[0]["sandbox"]
    out, _ = call(srv, "add_dimension", {"sandbox": sb, "dimension": {"name": "Driver", "elements": {"Uplift": {}}}})
    assert out["changes"] == [{"op": "add_dimension", "dimension": "Driver", "was": None}]
    assert call(srv, "diff_sandbox", {"sandbox": sb})[0]["structure"][0]["definition"]["name"] == "Driver"


def test_two_sandboxes_adding_one_cube_name_commit_once(tmp_path):
    """The second commit's refresh finds the name taken and stops (found by a random session, Nov 20:
    before, the base got the cube twice and the Rust ledger panicked on the next restructure)."""
    srv = server(tmp_path)
    for sb in ("a", "b"):
        call(srv, "create_sandbox", {"name": sb})
        call(srv, "add_cube", {"sandbox": sb, "cube": {"name": "Plan", "dimensions": ["Entity", "Time"]}})
    assert not call(srv, "commit_sandbox", {"sandbox": "a"})[1]
    out, err = call(srv, "commit_sandbox", {"sandbox": "b"})
    assert err and "Cube 'Plan' is defined twice" in out["problem"]
    assert [c["name"] for c in call(srv, "describe_model", {"document": True})[0]["document"]["cubes"]].count("Plan") == 1


# ----- the Rust server against the reference -----------------------------------------------------

def scripted():
    c = [("create_sandbox", {"name": "a"}), ("create_sandbox", {"name": "b"}), ("create_sandbox", {"name": "c"})]
    c += [write("a", "Sales", "10"), write("b", "Services", "20"), write("c", "Sales", "30"),
          ("read_cells", {"cube": "Finance", "cells": cells("Sales", "Local Amt") + cells("Services", "Local Amt") + cells("Sales", "Local Amt", Entity="NZ01")}),
          ("read_cells", {"cube": "Finance", "cells": cells("Sales") + cells("Sales", Time="Feb"), "sandbox": "a"}),
          ("write_cells", {"sandbox": "a", "cube": "Finance", "cells": [{"cell": cells(x, "Local Amt")[0], "value": "3"} for x in ("Materials", "Salaries")]}),
          ("drill_through", {"cube": "Finance", "cell": {"Account": "EBITDA", "Measure": "Local Amt"}, "limit": 4}),
          ("drill_through", {"cube": "Finance", "cell": {"Account": "Sales", "Measure": "Local Amt", "Entity": "AU01", "Time": "Jan"}}),
          ("explain_cell", {"cube": "Finance", "cell": {**F, "Account": "EBITDA", "Measure": "Local Amt", "Department": "All Departments"}}),
          ("diff_sandbox", {"sandbox": "a"}), ("diff_sandbox", {"sandbox": "a", "against": "c"}),
          ("commit_sandbox", {"sandbox": "a"}), ("commit_sandbox", {"sandbox": "b"}), ("commit_sandbox", {"sandbox": "c"}),
          ("commit_sandbox", {"sandbox": "c"}), read(None, "Sales", "Local Amt")]
    # A subset both changed: named in the refused commit.
    pick = lambda sb, e: ("save_subset", {"sandbox": sb, "dimension": "Account", "name": "Pick",  # noqa: E731
                                          "definition": {"picklist": {"elements": [e], "mode": "only"}}})
    c += [("create_sandbox", {"name": "d"}), ("create_sandbox", {"name": "e"}), pick("d", "Sales"), pick("e", "Services"),
          ("commit_sandbox", {"sandbox": "d"}), ("commit_sandbox", {"sandbox": "e"}), ("commit_sandbox", {"sandbox": "e"})]
    # Batches: good, refused part way, malformed.
    c += [as_batch([("create_sandbox", {"name": "f"}), write("f", "Sales", "1"), write("f", "Services", "2"),
                    ("read_cells", {"cube": "Finance", "sandbox": "f", "cells": cells("Sales", "Local Amt") + cells("Services", "Local Amt")}),
                    ("validate_sandbox", {"sandbox": "f"}), ("commit_sandbox", {"sandbox": "f"})]),
          as_batch([("create_sandbox", {"name": "g"}), write("g", "Sales", "1"), write("g", "Nope", "1"), ("commit_sandbox", {"sandbox": "g"})]),
          as_batch([("describe_model", {}), ("nope", {})]), ("batch", {"calls": [{"arguments": {}}]}), ("batch", {"calls": ["x"]}),
          ("batch", {"calls": [{"tool": "batch", "arguments": {}}]}), ("batch", {"calls": []}), ("batch", {}), ("batch", {"calls": {}}),
          ("batch", {"calls": [], "x": 1}), ("batch", {"calls": [{"tool": "describe_model"}] * 26}),
          as_batch([("read_cells", {"cube": "Finance"}), ("describe_model", {})]),
          ("batch", {"calls": [{"tool": "read_cells", "arguments": "x"}]})]
    # Spreads sharing what they have in common; describe_model in parts; add answers without the definition.
    totals = [{"cell": {**F, "Account": a, "Measure": "Local Amt", "Time": "FY"}, "value": "1.1"} for a in ("Revenue", "COGS", "Opex")]
    c += [("create_sandbox", {"name": "s"}),
          ("write_cells", {"sandbox": "s", "cube": "Finance", "spread": "proportional", "mode": "scale", "cells": totals}),
          ("write_cells", {"sandbox": "s", "cube": "Finance", "spread": "equal", "cells": [dict(t, value=str(100 * i)) for i, t in enumerate(totals)]}),
          ("write_cells", {"cube": "Finance", "spread": "proportional", "shape_from": {"Time": "Jan"}, "cells": totals[:2]}),
          ("describe_model", {"cube": "FX"}), ("describe_model", {"dimension": "account"}), ("describe_model", {"cube": "Finance", "sandbox": "s"}),
          ("describe_model", {"document": True}), ("describe_model", {"document": True, "sandbox": "s"}),
          ("describe_model", {"document": True, "dimension": "Time"}), ("describe_model", {"cube": "Nope"}),
          ("describe_model", {"dimension": "Nope"}), ("describe_model", {"cube": "Finance", "dimension": "Time"}),
          ("add_dimension", {"sandbox": "s", "dimension": {"name": "Driver", "elements": {"Uplift": {}}}}),
          ("add_cube", {"sandbox": "s", "cube": {"name": "Drivers", "dimensions": ["Entity", "Driver"]}}),
          ("describe_model", {"dimension": "Driver", "sandbox": "s"}), ("diff_sandbox", {"sandbox": "s"})]
    # Two sandboxes adding one cube name: the second commit stops.
    c += [("create_sandbox", {"name": "p1"}), ("create_sandbox", {"name": "p2"}),
          ("add_cube", {"sandbox": "p1", "cube": {"name": "Plan", "dimensions": ["Entity", "Time"]}}),
          ("add_cube", {"sandbox": "p2", "cube": {"name": "Plan", "dimensions": ["Entity", "Time"]}}),
          ("commit_sandbox", {"sandbox": "p1"}), ("commit_sandbox", {"sandbox": "p2"}), ("undo_structure", {"sandbox": "p2"}),
          ("commit_sandbox", {"sandbox": "p2"}), ("describe_model", {"cube": "Plan"})]
    # A shape_from spread in a sandbox with structure changes (its own engine).
    c += [("create_sandbox", {"name": "h"}),
          ("add_elements", {"sandbox": "h", "dimension": "Entity", "elements": ["AU02"], "under": "Group", "after": "AU01"}),
          ("write_cells", {"sandbox": "h", "cube": "Finance", "spread": "proportional", "shape_from": {"Entity": "AU01"},
                           "cells": [{"cell": {**F, "Entity": "AU02", "Account": "Revenue", "Measure": "Local Amt", "Time": "FY",
                                               "Department": "All Departments"}, "value": "900"}]}),
          ("read_slice", {"cube": "Finance", "sandbox": "h", "rows": {"dimension": "Account", "parent": "Revenue"},
                          "columns": {"dimension": "Entity", "parent": "Group"},
                          "filter": {"Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt", "Time": "FY", "Department": "All Departments"}}),
          ("commit_sandbox", {"sandbox": "h"})]
    return c


def test_agent_speed_matches_reference(binary, tmp_path):
    check_parity(binary, model_dir(tmp_path), scripted(), guard=False)


def random_batches(rng, n):
    """Random batches of reads, writes and sandbox steps, some refused part way."""
    accounts = ["Sales", "Services", "Materials", "Salaries", "Revenue", "Nope"]
    calls, open_ = [], []
    for i in range(n):
        batch = []
        for _ in range(rng.randint(1, 6)):
            r = rng.random()
            if r < 0.15 or not open_:
                name = f"s{i}_{len(batch)}"
                batch.append(("create_sandbox", {"name": name}))
                open_.append(name)
            elif r < 0.45:
                at = {"Entity": rng.choice(["AU01", "NZ01"]), "Time": rng.choice(["Jan", "Feb"])}
                batch.append(write(rng.choice(open_), rng.choice(accounts), str(rng.randint(-50, 500)), **at))
            elif r < 0.6:
                picked = rng.sample(accounts[:5], rng.randint(1, 4))
                sb = rng.choice(open_ + [None])
                batch.append(("read_cells", {"cube": "Finance", **({"sandbox": sb} if sb else {}),
                                             "cells": [cells(a, "Local Amt", Time=rng.choice(["Jan", "FY"]))[0] for a in picked]}))
            elif r < 0.75:
                batch.append(("commit_sandbox", {"sandbox": open_.pop(rng.randrange(len(open_)))}))
            elif r < 0.85:
                batch.append(("diff_sandbox", {"sandbox": rng.choice(open_)}))
            else:
                batch.append(("drill_through", {"cube": "Finance", "cell": {"Account": rng.choice(accounts[:5]), "Measure": "Local Amt"},
                                                "limit": rng.randint(1, 6)}))
        calls.append(as_batch(batch) if rng.random() < 0.7 else batch[0])
    return [(t, copy.deepcopy(a)) for t, a in calls]


def test_random_batches_match_reference(binary, tmp_path):
    for seed in (1, 2):
        check_parity(binary, model_dir(tmp_path / str(seed)), random_batches(random.Random(seed), 80), guard=False)
