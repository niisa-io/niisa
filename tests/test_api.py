# SPDX-License-Identifier: AGPL-3.0-only
"""The Stage 1 agent API and its MCP server, on the hand-built model.
Values are checked against the reference Evaluator (full recompute) as the oracle: after any
sequence of sandbox writes and commits, the base must equal an Evaluator over the committed
inputs, and a sandbox must equal one over the base inputs plus its writes.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

import pytest

from conftest import FINANCE_INPUTS, FX_INPUTS, MODEL, build, cell
from niisa_ref.api import DATA_OPERATIONS, OPERATIONS, SPREAD_METHODS, STRUCTURE_OPERATIONS, Api, ApiError
from niisa_ref.errors import DataError, NiisaError
from niisa_ref.evaluator import Evaluator
from niisa_ref.mcp_server import TOOLS

ROOT = Path(__file__).resolve().parent.parent
LOCAL = {"Measure": "Local Amt", "Time": "Jan", "Entity": "AU01", "Currency": "AUD"}


@pytest.fixture
def api():
    model, ev = build()
    return Api(model, {c: dict(ev.states[c].inputs) for c in model.cubes})


def value(api, c, sandbox=None, cube="Finance"):
    return api.read_cells(cube, [c], sandbox=sandbox)["cells"][0]["value"]


def oracle(api, engine):
    """An Evaluator over an engine's inputs: the answer key for that state."""
    return Evaluator(api.model, {n: {k: engine.leaf[n][k] for k in engine.inputs[n]} for n in api.model.cubes})


def assert_matches_oracle(api, engine):
    ev = oracle(api, engine)
    finance = api.model.cube("Finance")
    for dims in [cell(), cell(account="Revenue"), cell(entity="AU01", account="Gross Margin"), cell(month="FY"),
                 cell(account="Margin %"), cell(account="Allocated Overhead", dept="Ops", entity="AU01", ccy="AUD"),
                 cell(account="Sales", measure="Local Amt", ccy="AUD")]:
        coord = finance.coord(dims)
        assert engine.value("Finance", coord) == ev.value("Finance", coord), dims
    assert dict(ev.leaf_cells("Finance")) == {k: v for k, v in engine.leaf_cells("Finance").items() if v is not None}


# ----- the surface ---------------------------------------------------------------------------
def test_fourteen_operations_and_one_tool_each():
    assert len(OPERATIONS) == 14
    assert [t["name"] for t in TOOLS] == ["guide"] + OPERATIONS + STRUCTURE_OPERATIONS + DATA_OPERATIONS + ["copy_slice", "create_model", "rename_model", "delete_model", "restore_model", "copy_to_model", "export_model", "import_model", "server_log", "report_issue", "list_access", "create_principal", "create_token", "revoke_token", "grant", "revoke", "activity", "batch"]  # the server's own
    for op in OPERATIONS + STRUCTURE_OPERATIONS + DATA_OPERATIONS:
        assert callable(getattr(Api, op))


def test_describe_model_gives_defaults_and_conventions(api):
    d = api.describe_model()
    dims = {x["name"]: x for x in d["dimensions"]}
    assert dims["Account"]["default"] == "EBITDA"
    assert dims["Scenario"]["default"] == "Actual"
    assert dims["Measure"]["default"] is None and dims["Measure"]["elements_list"] == ["Local Amt", "Reporting Amt"]
    assert d["context"] == {"state": "base", "base_version": 0}
    assert any("spread" in c for c in d["conventions"])


def test_search_by_alias_partial_and_typo(api):
    hit = api.search_elements("fte")["matches"]
    assert [(m["element"], m["match"]) for m in hit] == [("Headcount", "exact")]
    assert {m["element"] for m in api.search_elements("sal", dimension="Account")["matches"]} == {"Sales", "Salaries"}
    typo = api.search_elements("Salries")["matches"]
    assert typo[0]["element"] == "Salaries" and typo[0]["match"] == "close"
    with pytest.raises(ApiError) as exc:
        api.search_elements("x", dimension="Acount")
    assert "Account" in exc.value.valid_options


# ----- reads ---------------------------------------------------------------------------------
def test_read_cells_matches_evaluator_and_defaults_dimensions(api):
    model, ev = build()
    assert value(api, {"Measure": "Reporting Amt", "Time": "Jan"}) == str(ev.read("Finance", cell()))
    assert value(api, {"Measure": "Reporting Amt", "Account": "Margin %", "Time": "Jan"}) == ev.read("Finance", cell(account="Margin %"))


def test_read_errors_say_what_to_do(api):
    with pytest.raises(ApiError) as exc:
        api.read_cells("Finance", [{"Time": "Jan"}])
    assert exc.value.valid_options == ["Local Amt", "Reporting Amt"] and "Measure" in exc.value.suggestion
    with pytest.raises(NiisaError) as exc:
        api.read_cells("Finance", [{"Measure": "Local Amt", "Account": "Revnue"}])
    assert "Revenue" in exc.value.valid_options
    with pytest.raises(NiisaError) as exc:
        api.read_cells("Finanse", [{}])
    assert "Finance" in exc.value.valid_options


def test_read_slice_children_weights_top_and_variance(api):
    s = api.read_slice("Finance", rows={"dimension": "Account", "parent": "EBITDA"}, filter={"Measure": "Reporting Amt", "Time": "Jan"})
    assert s["rows"] == [{"row": "Gross Margin", "value": "1500.16"}, {"row": "Opex", "weight_in_parent": -1, "value": "400.00"}]
    assert s["fixed"]["Time"] == "Jan" and s["context"]["cube"] == "Finance"
    leaves = api.read_slice("Finance", rows={"dimension": "Account", "parent": "EBITDA", "leaves": True},
                            filter={"Measure": "Local Amt", "Time": "Jan"}, top=2)
    assert [r["row"] for r in leaves["rows"]] == ["Sales", "Materials"]
    v = api.read_slice("Finance", rows={"dimension": "Entity"}, filter={"Measure": "Local Amt", "Account": "Sales"},
                       compare_with={"Time": "Feb"})
    au = next(r for r in v["rows"] if r["row"] == "AU01")
    assert (au["value"], au["compare"], au["variance"]) == ("3000.00", "2000.00", "1000.00")  # FY vs Feb
    grid = api.read_slice("Finance", rows={"dimension": "Entity"}, columns={"dimension": "Time"}, filter={"Measure": "Local Amt", "Account": "Sales"})
    assert grid["columns"] == ["Jan", "Feb"] and grid["rows"][0]["values"] == ["1000.00", "2000.00"]
    one = api.read_slice("Finance", rows={"dimension": "Account", "parent": "EBITDA", "leaves": True},
                         filter={"Measure": "Local Amt"}, limit=2)
    assert len(one["rows"]) == 2 and "truncated" in one


# ----- sandboxes -----------------------------------------------------------------------------
def test_sandbox_writes_are_isolated_and_match_oracle(api):
    before = value(api, {"Measure": "Reporting Amt"})
    sb = api.create_sandbox("plan")["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}, "value": "1500.00"}], op_id="a")
    assert value(api, {"Measure": "Reporting Amt"}) == before
    assert value(api, {"Measure": "Reporting Amt"}, sb) != before
    assert_matches_oracle(api, api.sandboxes[sb].engine)
    d = api.diff_sandbox(sb, cube="Finance", cells=[{"Measure": "Reporting Amt", "Time": "Jan"}])
    assert d["changed_inputs"] == 1 and d["changes"][0]["against"] == "1000.00"
    assert d["cells"][0]["difference"] == "500.00"
    assert api.discard_sandbox(sb)["writes_dropped"] == 1
    with pytest.raises(ApiError):
        api.read_cells("Finance", [{"Measure": "Local Amt"}], sandbox=sb)


def test_retry_with_same_op_id_is_not_applied_twice(api):
    sb = api.create_sandbox()["sandbox"]
    c = {**LOCAL, "Account": "Revenue", "Department": "Ops"}
    first = api.write_cells(sb, "Finance", [{"cell": c, "value": "900.00"}], op_id="x", spread="proportional")
    again = api.write_cells(sb, "Finance", [{"cell": c, "value": "1.00"}], op_id="x", spread="proportional")
    assert again["replayed"] and again["written"] == first["written"]
    assert value(api, c, sb) == "900.00"


def test_a_bad_cell_writes_nothing(api):
    sb = api.create_sandbox()["sandbox"]
    good = {"cell": {**LOCAL, "Account": "Sales", "Department": "Ops"}, "value": "5.00"}
    bad = {"cell": {**LOCAL, "Account": "Sales", "Department": "Ops"}, "value": "5.001"}
    with pytest.raises(NiisaError):
        api.write_cells(sb, "Finance", [good, bad])
    assert api.sandboxes[sb].writes == {}


@pytest.mark.parametrize("method,target", [
    ("proportional", "1234.57"), ("equal", "1000.01"), ("equal", "-7.03"), ("proportional", "0.01")])
def test_spreads_hit_the_total_exactly(api, method, target):
    sb = api.create_sandbox()["sandbox"]
    total = {"Measure": "Local Amt", "Time": "Jan", "Account": "Revenue"}
    out = api.write_cells(sb, "Finance", [{"cell": total, "value": target}], spread=method)
    assert value(api, total, sb) == target
    assert out["spreads"][0]["method"] == method
    assert_matches_oracle(api, api.sandboxes[sb].engine)


def test_spread_errors(api):
    sb = api.create_sandbox()["sandbox"]
    total = {"Measure": "Local Amt", "Time": "Jan", "Account": "Revenue"}
    with pytest.raises(ApiError) as exc:
        api.write_cells(sb, "Finance", [{"cell": total, "value": "10.00"}])
    assert exc.value.valid_options == SPREAD_METHODS and "Sales" in exc.value.problem
    with pytest.raises(ApiError) as exc:  # Reporting Amt totals include rule cells
        api.write_cells(sb, "Finance", [{"cell": {**total, "Measure": "Reporting Amt"}, "value": "10.00"}], spread="equal")
    assert "rules" in exc.value.problem
    with pytest.raises(ApiError):  # nothing to scale
        api.write_cells(sb, "Finance", [{"cell": {**total, "Time": "Feb", "Entity": "NZ01"}, "value": "10.00"}], spread="proportional")


def test_commit_needs_validation_and_a_current_base(api):
    a = api.create_sandbox("a")["sandbox"]
    b = api.create_sandbox("b")["sandbox"]
    sales = {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}
    api.write_cells(a, "Finance", [{"cell": sales, "value": "1100.00"}], op_id="a1")
    api.write_cells(b, "Finance", [{"cell": sales, "value": "1200.00"}], op_id="b1")
    assert api.commit_sandbox(a)["version"] == 1  # commit validates by itself
    assert value(api, sales) == "1100.00"
    # b is now behind the base and touches the same cell.
    assert not api.validate_sandbox(b)["valid"]
    assert api.diff_sandbox(b)["conflicts"] == [{"cube": "Finance", "cell": api.model.cube("Finance").names(
        api.model.cube("Finance").coord({**cell(measure="Local Amt"), **sales}))}]
    # commit refreshes b (8a.5c), finds the cell both changed, and stops with b refreshed.
    with pytest.raises(ApiError) as exc:
        api.commit_sandbox(b)
    assert "Account=Sales" in exc.value.problem and "refreshed onto version 1" in exc.value.problem
    assert api.diff_sandbox(b)["conflicts"] == []
    assert value(api, sales, b) == "1200.00"  # the refreshed sandbox still reads its own write
    assert_matches_oracle(api, api.sandboxes[b].engine)
    api.commit_sandbox(b, keep_mine=True)
    assert value(api, sales) == "1200.00"
    history = api.explain_cell("Finance", sales)["history"]
    assert [(h["version"], h["op_id"], h["new"]) for h in history] == [(1, "a1", "1100.00"), (2, "b1", "1200.00")]
    assert_matches_oracle(api, api.base)


FEB_REVENUE = {"Measure": "Local Amt", "Time": "Feb", "Entity": "AU01", "Currency": "AUD", "Account": "Revenue"}


def test_spread_in_the_shape_of_another_slice(api):
    """'Spread 3,000 across Feb revenue in the shape of Jan': one call, total exact, pattern
    followed, and cells outside the pattern cleared."""
    sb = api.create_sandbox()["sandbox"]
    stray = {**FEB_REVENUE, "Account": "Services", "Department": "Sales Dept"}  # not in Jan's pattern
    api.write_cells(sb, "Finance", [{"cell": stray, "value": "77.00"}])
    out = api.write_cells(sb, "Finance", [{"cell": FEB_REVENUE, "value": "3000.00"}], spread="proportional",
                          shape_from={"Time": "Jan"})
    s = out["spreads"][0]
    assert (s["total_was"], s["total_now"], s["cleared"]) == ("2077.00", "3000.00", 1)
    # Jan AU01 AUD revenue: Sales/Sales Dept 1000, Services/Ops 500 -> 2:1.
    assert value(api, {**FEB_REVENUE, "Account": "Sales", "Department": "Sales Dept"}, sb) == "2000.00"
    assert value(api, {**FEB_REVENUE, "Account": "Services", "Department": "Ops"}, sb) == "1000.00"
    assert value(api, stray, sb) is None
    assert_matches_oracle(api, api.sandboxes[sb].engine)


def test_add_mode_lands_on_top(api):
    sb = api.create_sandbox()["sandbox"]
    out = api.write_cells(sb, "Finance", [{"cell": FEB_REVENUE, "value": "500.00"}], spread="proportional",
                          shape_from={"Time": "Jan"}, mode="add")
    assert (out["spreads"][0]["total_was"], out["spreads"][0]["total_now"]) == ("2000.00", "2500.00")
    assert value(api, {**FEB_REVENUE, "Account": "Sales", "Department": "Sales Dept"}, sb) == "2333.33"
    leaf = {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}
    api.write_cells(sb, "Finance", [{"cell": leaf, "value": "0.50"}, {"cell": leaf, "value": "0.25"}], mode="add")
    assert value(api, leaf, sb) == "1000.75"
    assert_matches_oracle(api, api.sandboxes[sb].engine)


def test_scale_multiplies_what_is_there(api):
    """mode 'scale': a leaf is multiplied and rounded; a total becomes round(total x factor) exactly,
    spread in its own shape, so the agent never does the arithmetic."""
    sb = api.create_sandbox()["sandbox"]
    leaf = {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}
    before = Decimal(value(api, leaf, sb))
    api.write_cells(sb, "Finance", [{"cell": leaf, "value": "1.0333"}], mode="scale")
    assert value(api, leaf, sb) == str((before * Decimal("1.0333")).quantize(Decimal("0.01"), ROUND_HALF_EVEN))
    out = api.write_cells(sb, "Finance", [{"cell": FEB_REVENUE, "value": "0.97"}], mode="scale")
    s = out["spreads"][0]
    assert s["method"] == "proportional"
    assert s["total_now"] == str((Decimal(s["total_was"]) * Decimal("0.97")).quantize(Decimal("0.01"), ROUND_HALF_EVEN))
    with pytest.raises(ApiError):
        api.write_cells(sb, "Finance", [{"cell": leaf, "value": "abc"}], mode="scale")
    assert_matches_oracle(api, api.sandboxes[sb].engine)


def test_shape_from_errors(api):
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(ApiError):  # needs a proportional spread
        api.write_cells(sb, "Finance", [{"cell": FEB_REVENUE, "value": "1.00"}], spread="equal", shape_from={"Time": "Jan"})
    with pytest.raises(ApiError):  # a total cannot stand in for a leaf
        api.write_cells(sb, "Finance", [{"cell": FEB_REVENUE, "value": "1.00"}], spread="proportional", shape_from={"Time": "FY"})
    with pytest.raises(ApiError) as exc:  # NZ01 has no Feb revenue to follow
        api.write_cells(sb, "Finance", [{"cell": {**FEB_REVENUE, "Time": "Jan", "Entity": "NZ01", "Currency": "NZD"}, "value": "1.00"}],
                        spread="proportional", shape_from={"Time": "Feb"})
    assert "no inputs" in exc.value.problem
    with pytest.raises(ApiError):
        api.write_cells(sb, "Finance", [{"cell": FEB_REVENUE, "value": "1.00"}], spread="proportional", mode="replace")


def test_roll_back_a_commit(api):
    sales = {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}
    ops = {**LOCAL, "Account": "Services", "Department": "Ops"}
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": sales, "value": "1.00"}, {"cell": ops, "value": "2.00"}])
    api.commit_sandbox(sb)  # version 1
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": ops, "value": "3.00"}])
    api.commit_sandbox(sb)  # version 2 changes ops again
    r = api.create_sandbox(revert_version=1)
    assert r["writes"] == 1 and r["skipped"][0]["changed_again_in"] == 2
    assert value(api, sales, r["sandbox"]) == "1000.00"
    api.commit_sandbox(r["sandbox"])
    assert (value(api, sales), value(api, ops)) == ("1000.00", "3.00")
    assert [h["op_id"] for h in api.explain_cell("Finance", sales)["history"]] == [None, "revert-v1"]
    with pytest.raises(ApiError) as exc:
        api.create_sandbox(revert_version=9)
    assert exc.value.valid_options == ["1", "2", "3"]
    assert_matches_oracle(api, api.base)


def test_a_sandbox_validated_before_another_commit_is_refreshed_by_its_commit(api):
    a, b = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    api.write_cells(a, "Finance", [{"cell": {**LOCAL, "Account": "Sales", "Department": "Ops"}, "value": "1.00"}])
    api.write_cells(b, "Finance", [{"cell": {**LOCAL, "Account": "Services", "Department": "Ops"}, "value": "2.00"}])
    assert api.validate_sandbox(a)["valid"] and api.validate_sandbox(b)["valid"]
    api.commit_sandbox(a)
    done = api.commit_sandbox(b)  # validated before the base moved: refreshed, validated again, committed
    assert (done["version"], done["refreshed_from_version"]) == (2, 0)
    assert value(api, {**LOCAL, "Account": "Sales", "Department": "Ops"}) == "1.00"


def test_branch_from_a_sandbox_copies_its_writes(api):
    a = api.create_sandbox()["sandbox"]
    c = {**LOCAL, "Account": "Materials", "Department": "Ops"}
    api.write_cells(a, "Finance", [{"cell": c, "value": "10.00"}])
    b = api.create_sandbox(from_sandbox=a)["sandbox"]
    api.write_cells(b, "Finance", [{"cell": c, "value": "20.00"}])
    assert (value(api, c, a), value(api, c, b)) == ("10.00", "20.00")
    assert api.diff_sandbox(b, against=a)["changes"][0]["sandbox"] == "20.00"


def test_random_sandbox_sessions_match_oracle(api):
    rng = random.Random(5)
    finance = api.model.cube("Finance")
    leaves = [(e, a, d, t, c) for e, a, d, t, c, _ in FINANCE_INPUTS]
    for _ in range(6):
        sb = api.create_sandbox()["sandbox"]
        for i in range(rng.randint(1, 4)):
            e, a, d, t, c = rng.choice(leaves)
            v = "" if rng.random() < 0.15 else str(Decimal(rng.randint(-50000, 50000)).scaleb(-2 if a != "Headcount" else -1))
            target = {"Entity": e, "Account": a, "Department": d, "Time": t, "Currency": c, "Measure": "Local Amt"}
            api.write_cells(sb, "Finance", [{"cell": target, "value": v}], op_id=f"{sb}-{i}")
        assert_matches_oracle(api, api.sandboxes[sb].engine)
        if rng.random() < 0.7:
            api.validate_sandbox(sb)
            api.commit_sandbox(sb)
        else:
            api.discard_sandbox(sb)
        assert_matches_oracle(api, api.base)
    assert finance  # the model was exercised through names only


def test_explain_and_drill_through(api):
    e = api.explain_cell("Finance", {"Measure": "Reporting Amt", "Account": "Margin %", "Time": "Jan"})
    assert e["source"] == "rule" and e["rule"] == "margin_pct"
    d = api.drill_through("Finance", {"Measure": "Local Amt", "Time": "Jan", "Account": "Gross Margin"})
    total = sum(Decimal(r["value"]) * r["weight"] for r in d["rows"])
    assert str(total) == value(api, {"Measure": "Local Amt", "Time": "Jan", "Account": "Gross Margin"})
    assert "transaction store" in d["note"]


# ----- the MCP server over stdio -------------------------------------------------------------
def test_mcp_session_over_stdio(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "model.json").write_text(json.dumps(MODEL))
    rows = ["Entity,Account,Department,Time,Scenario,Currency,Measure,value"]
    rows += [f"{e},{a},{d},{t},Actual,{c},Local Amt,{v}" for e, a, d, t, c, v in FINANCE_INPUTS]
    (tmp_path / "data" / "Finance.csv").write_text("\n".join(rows) + "\n")
    (tmp_path / "data" / "FX.csv").write_text("\n".join(["Currency,Time,FX Measure,value"] + [f"{c},{t},Rate,{v}" for c, t, v in FX_INPUTS]) + "\n")
    proc = subprocess.Popen([sys.executable, "-m", "niisa_ref", "serve", str(tmp_path)], cwd=ROOT, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    next_id = iter(range(1, 1000))

    def rpc(method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            msg["id"] = next(next_id)
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        return None if notify else json.loads(proc.stdout.readline())

    def call(tool, **args):
        r = rpc("tools/call", {"name": tool, "arguments": args})["result"]
        return r["isError"], json.loads(r["content"][0]["text"])

    try:
        init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}})
        assert init["result"]["protocolVersion"] == "2025-06-18" and "tools" in init["result"]["capabilities"]
        rpc("notifications/initialized", notify=True)
        assert len(rpc("tools/list")["result"]["tools"]) == 52  # guide, 14 planning tools, 22 structure tools, load_cube, load_data, copy_slice, export, 7 model tools, server_log, report_issue, activity and batch
        err, model = call("describe_model")
        assert not err and model["model"] == "hand_built"
        err, sb = call("create_sandbox", name="budget")
        err, w = call("write_cells", sandbox=sb["sandbox"], cube="Finance",
                      cells=[{"cell": {"Measure": "Local Amt", "Time": "Jan", "Account": "Revenue"}, "value": "3000.00"}])
        assert err and w["valid_options"] == SPREAD_METHODS  # the agent is told how to fix it
        err, w = call("write_cells", sandbox=sb["sandbox"], cube="Finance", spread="proportional", op_id="1",
                      cells=[{"cell": {"Measure": "Local Amt", "Time": "Jan", "Account": "Revenue"}, "value": "3000.00"}])
        assert not err and w["spreads"]
        assert call("validate_sandbox", sandbox=sb["sandbox"])[1]["valid"]
        assert call("commit_sandbox", sandbox=sb["sandbox"])[1]["version"] == 1
        err, r = call("read_cells", cube="Finance", cells=[{"Measure": "Local Amt", "Time": "Jan", "Account": "Revenue"}])
        assert r["cells"][0]["value"] == "3000.00" and r["context"]["base_version"] == 1
        err, bad = call("read_cells", cube="Finance", cells=[{}], bogus=1)
        assert err and bad["error"] == "ArgumentError"
        assert rpc("tools/call", {"name": "nope"})["error"]["code"] == -32602
        assert rpc("no/such")["error"]["code"] == -32601
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)
    assert proc.returncode == 0, proc.stderr.read()


# ----- usage reporting -----------------------------------------------------------------------
def test_server_call_log_and_usage_report(api, tmp_path):
    from niisa_ref.mcp_server import Server
    from niisa_ref.usage_report import turns

    log = tmp_path / "calls.jsonl"
    server = Server(api, call_log=str(log))
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "describe_model", "arguments": {}}})
    server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_cells", "arguments": {"cube": "Nope", "cells": [{}]}}})
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert [(r["tool"], r["error"]) for r in records] == [("describe_model", False), ("read_cells", True)]
    assert all(r["server_ms"] >= 0 and r["response_chars"] > 0 for r in records)

    # A minimal transcript: one prompt, two model requests, one niisa call 1.5 s long.
    t0 = records[0]["ts"] - 1
    iso = lambda s: __import__("datetime").datetime.utcfromtimestamp(t0 + s).isoformat() + "Z"  # noqa: E731
    usage = lambda i, o: {"input_tokens": i, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": o}  # noqa: E731
    lines = [
        {"type": "user", "timestamp": iso(0), "message": {"role": "user", "content": "show EBITDA"}},
        {"type": "assistant", "timestamp": iso(0.5), "requestId": "r1", "message": {"usage": usage(5, 50), "content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__niisa__describe_model", "input": {}}]}},
        {"type": "user", "timestamp": iso(2.0), "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x" * 400}]},
         "toolUseResult": {}},
        {"type": "assistant", "timestamp": iso(4.0), "requestId": "r2", "message": {"usage": usage(7, 70), "content": [{"type": "text", "text": "done"}]}},
        {"type": "user", "timestamp": iso(9.0), "message": {"content": "<command-name>/clear</command-name>"}},  # not a prompt
    ]
    path = tmp_path / "t.jsonl"
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    [turn] = turns(path, log)
    row = turn.row()
    assert (row["wall_s"], row["model_s"], row["model_requests"]) == (4.0, 2.5, 2)
    assert (row["input_tokens"], row["cache_read_tokens"], row["output_tokens"]) == (12, 2000, 120)
    assert (row["niisa_calls"], row["niisa_round_trip_s"], row["niisa_result_tokens_est"]) == (1, 1.5, 100)
    assert row["niisa_server_ms"] is not None


# ----- spread patterns and rounding --------------------------------------------------------
REVENUE = {"Measure": "Local Amt", "Time": "Jan", "Entity": "AU01", "Currency": "AUD", "Account": "Revenue"}
SALES = {**REVENUE, "Account": "Sales", "Department": "Sales Dept"}
SERVICES = {**REVENUE, "Account": "Services", "Department": "Ops"}


def test_rounding_keeps_a_small_spread_in_shape(api):
    """0.07 over 24 cells: seven cells of 0.01, not one cell holding all of it."""
    sb = api.create_sandbox()["sandbox"]
    total = {"Measure": "Local Amt", "Time": "Jan", "Account": "Revenue"}
    out = api.write_cells(sb, "Finance", [{"cell": total, "value": "0.07"}], spread="equal")
    assert out["written"] == 24 and out["spreads"][0]["total_now"] == "0.07"
    assert "cells" not in out and out["cleared"] == 17  # larger writes are summarised, not listed
    changes = api.diff_sandbox(sb, limit=100)["changes"]
    values = [Decimal(c["sandbox"]) for c in changes if c["sandbox"] is not None]
    assert sorted(values) == [Decimal("0.01")] * 7


def test_every_cell_is_within_one_unit_of_its_exact_share(api):
    rng = random.Random(3)
    for _ in range(25):
        sb = api.create_sandbox()["sandbox"]
        target = Decimal(rng.randint(-10**6, 10**6)).scaleb(-2)
        out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": str(target)}], spread="proportional")
        assert out["spreads"][0]["total_now"] == (str(target) if target else None)
        sales, services = (Decimal(value(api, c, sb) or 0) for c in (SALES, SERVICES))
        exact = target * 2 / 3  # Jan AU01 AUD revenue is Sales 1000, Services 500
        assert abs(sales - exact) < Decimal("0.01") and abs(services - (target - exact)) < Decimal("0.01")
        api.discard_sandbox(sb)


def test_spread_to_zero_and_back_restores_the_pattern(api):
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "0"}], spread="proportional")
    assert (value(api, SALES, sb), value(api, SERVICES, sb)) == (None, None)
    with pytest.raises(ApiError) as exc:  # nothing left to scale; the error points at the remembered pattern
        api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "3000.00"}], spread="proportional")
    assert "last_pattern" in exc.value.suggestion
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "3000.00"}], spread="last_pattern")
    assert (value(api, SALES, sb), value(api, SERVICES, sb)) == ("2000.00", "1000.00")
    assert out["spreads"][0]["method"] == "last_pattern"
    assert_matches_oracle(api, api.sandboxes[sb].engine)


@pytest.mark.parametrize("empty", ["", "  ", None])
def test_an_empty_value_on_a_total_clears_it(api, empty):
    """As on a leaf, an empty value clears: spread onto a total, it clears every input under it
    ('set'), or changes nothing ('add'). It used to stop the server with an internal error."""
    sb = api.create_sandbox()["sandbox"]
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "100.00"}], spread="proportional", mode="add")
    sales, services = value(api, SALES, sb), value(api, SERVICES, sb)
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": empty}], spread="proportional", mode="add")
    assert (value(api, SALES, sb), value(api, SERVICES, sb)) == (sales, services)
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": empty}], spread="equal")
    assert (value(api, SALES, sb), value(api, SERVICES, sb), value(api, REVENUE, sb)) == (None, None, None)
    assert out["spreads"][0]["value"] is None and out["spreads"][0]["cleared"] == out["spreads"][0]["leaf_cells"]
    assert_matches_oracle(api, api.sandboxes[sb].engine)


def leaves_under_revenue(api, sb):
    cells = [{**REVENUE, "Account": a, "Department": d} for a in ("Sales", "Services") for d in ("Sales Dept", "Ops", "Corporate")]
    return [c["value"] for c in api.read_cells("Finance", cells, sandbox=sb)["cells"]]


def test_repeat_writes_the_value_into_every_leaf(api):
    """repeat gives every input leaf under the total the value itself (one price for many
    products), with mode set or add; scale is refused, and no pattern is remembered."""
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "300.00"}], spread="equal")
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "12.50"}], spread="repeat")
    assert leaves_under_revenue(api, sb) == ["12.50"] * 6 and value(api, REVENUE, sb) == "75.00"
    entry = out["spreads"][0]
    assert (entry["method"], entry["value"], entry["leaf_cells"], entry["new_cells"], entry["total_now"]) == ("repeat", "12.50", 6, 0, "75.00")
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "1.00"}], spread="repeat", mode="add")
    assert leaves_under_revenue(api, sb) == ["13.50"] * 6
    with pytest.raises(ApiError, match="cannot take mode 'scale'") as exc:
        api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "2"}], spread="repeat", mode="scale")
    assert exc.value.valid_options == ["set", "add"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "600.00"}], spread="last_pattern")  # the equal pattern, not repeat's
    assert leaves_under_revenue(api, sb) == ["100.00"] * 6
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": ""}], spread="repeat")
    assert leaves_under_revenue(api, sb) == [None] * 6
    assert_matches_oracle(api, api.sandboxes[sb].engine)


def test_a_spread_may_fill_only_so_many_empty_cells(api):
    """Spread safety: a spread filling more than max_new_spread_cells cells that hold no input is
    refused; inputs already there do not count, so respreading existing data is never limited."""
    api.model.settings = {"max_new_spread_cells": 3}
    assert api.describe_model()["settings"] == {"max_new_spread_cells": 3}
    sb = api.create_sandbox()["sandbox"]
    filled = sum(v is None for v in leaves_under_revenue(api, sb))
    assert filled > 3
    for spread in ("equal", "repeat"):
        with pytest.raises(ApiError) as exc:
            api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "60.00"}], spread=spread)
        assert exc.value.problem.endswith(f" with '{spread}' would fill {filled} empty cells, over this model's limit of 3 "
                                          "(its max_new_spread_cells setting).")
        assert exc.value.suggestion.startswith("Use shape_from")
    assert api.sandboxes[sb].writes == {}
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "60.00"}], spread="proportional")
    assert out["spreads"][0]["new_cells"] == 0
    api.model.settings = {"max_new_spread_cells": filled}
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "60.00"}], spread="equal")
    assert out["spreads"][0]["new_cells"] == filled
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "66.00"}], spread="equal")  # now all held input
    assert out["spreads"][0]["new_cells"] == 0


def test_the_empty_total_error_leads_with_shape_from(api):
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": ""}], spread="equal")
    with pytest.raises(ApiError) as exc:
        api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "5.00"}], spread="proportional")
    assert exc.value.suggestion.startswith("This total was spread before") and "Use shape_from to follow a slice that has data" in exc.value.suggestion
    assert "'repeat' fills every combination under the total, up to 1000 empty cells" in exc.value.suggestion


@pytest.mark.parametrize("settings,problem", [
    ([1], "The model's 'settings' must be an object."),
    ({"max_cells": 1}, "Unknown setting 'max_cells'."),
    ({"max_new_spread_cells": "10"}, "Setting 'max_new_spread_cells' must be a whole number from 0 to 1000000000, not '10'."),
    ({"max_new_spread_cells": True}, "Setting 'max_new_spread_cells' must be a whole number from 0 to 1000000000, not True."),
    ({"max_new_spread_cells": -1}, "Setting 'max_new_spread_cells' must be a whole number from 0 to 1000000000, not -1."),
    ({"decimal": ";"}, "Setting 'decimal' must be \".\" or \",\", not ';'."),
    ({"decimal": [","]}, "Setting 'decimal' must be \".\" or \",\", not [',']."),
])
def test_model_settings_are_checked(settings, problem):
    from niisa_ref import Model
    from niisa_ref.errors import ModelError
    with pytest.raises(ModelError) as exc:
        Model.from_dict({**MODEL, "settings": settings})
    assert exc.value.problem == problem
    assert Model.from_dict({**MODEL, "settings": {"max_new_spread_cells": 0}}).settings == {"max_new_spread_cells": 0, "decimal": ".", "max_rule_fan_cells": 100_000}
    assert Model.from_dict({**MODEL, "settings": {"decimal": ","}}).settings == {"max_new_spread_cells": 1000, "decimal": ",", "max_rule_fan_cells": 100_000}
    assert Model.from_dict(MODEL).settings == {"max_new_spread_cells": 1000, "decimal": ".", "max_rule_fan_cells": 100_000}


@pytest.mark.parametrize("zero", ["", None, "0", "0.00"])
def test_zero_proportionally_onto_an_empty_total_does_nothing(api, zero):
    """A proportional spread of zero has nothing to follow on an empty total, but nothing is
    needed: it succeeds without writing, and keeps the earlier pattern for last_pattern."""
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "300.00"}], spread="equal")
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": zero}], spread="proportional")
    assert value(api, REVENUE, sb) is None
    for mode in ("set", "add"):
        out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": zero}], spread="proportional", mode=mode)
        assert out["written"] == 0 and out["spreads"][0]["leaf_cells"] == 0
    with pytest.raises(ApiError, match="no existing inputs to follow"):  # a non-zero value still needs a shape
        api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "0.01"}], spread="proportional")
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "300.00"}], spread="last_pattern")
    assert (value(api, SALES, sb), value(api, SERVICES, sb)) == ("50.00", "50.00")


def test_zero_proportionally_clears_inputs_the_shape_does_not_reach(api):
    """With shape_from an empty slice, zero still sets the total: its own inputs are cleared."""
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "300.00"}], spread="equal")
    out = api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": ""}], spread="proportional", shape_from={"Time": "Feb"})
    assert value(api, REVENUE, sb) is None and out["spreads"][0]["cleared"] == 6
    assert_matches_oracle(api, api.sandboxes[sb].engine)


@pytest.mark.parametrize("bad", ["abc", "NaN", "Infinity", "-inf", [1], True, "1,000"])
def test_a_value_that_is_not_a_number_cannot_be_spread(api, bad):
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(DataError) as exc:
        api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": bad}], spread="proportional")
    assert exc.value.problem.startswith("Cell Entity=AU01, Account=Revenue, ")
    assert exc.value.problem.endswith(f" is a total, and the value {bad!r} to spread onto it is not a number.")
    assert '"" to clear every input' in exc.value.suggestion
    assert api.sandboxes[sb].writes == {}


def test_spread_down_to_a_tiny_total_and_back(api):
    """Proportional respreading from 0.01 has nothing left of the 2:1 shape; last_pattern does."""
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "0.01"}], spread="proportional")
    plain = api.create_sandbox(from_sandbox=sb)["sandbox"]
    api.write_cells(plain, "Finance", [{"cell": REVENUE, "value": "1500.00"}], spread="proportional")
    assert (value(api, SALES, plain), value(api, SERVICES, plain)) == ("1500.00", None)  # the shape is lost
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "1500.00"}], spread="last_pattern")
    assert (value(api, SALES, sb), value(api, SERVICES, sb)) == ("1000.00", "500.00")


def test_last_pattern_add_mode_and_errors(api):
    sb = api.create_sandbox()["sandbox"]
    with pytest.raises(ApiError) as exc:
        api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "1.00"}], spread="last_pattern")
    assert exc.value.valid_options == ["proportional", "equal"]
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "1500.00"}], spread="proportional")
    api.write_cells(sb, "Finance", [{"cell": REVENUE, "value": "300.00"}], spread="last_pattern", mode="add")
    assert (value(api, SALES, sb), value(api, SERVICES, sb)) == ("1200.00", "600.00")


def test_patterns_survive_commit_and_are_not_overwritten_by_stale_copies(api):
    a = api.create_sandbox()["sandbox"]
    stale = api.create_sandbox()["sandbox"]  # branched before a's spread
    api.write_cells(a, "Finance", [{"cell": REVENUE, "value": "0"}], spread="proportional", op_id="zero-revenue")
    api.commit_sandbox(a)  # version 1
    explained = api.explain_cell("Finance", REVENUE)
    assert explained["last_spread"]["version"] == 1 and explained["last_spread"]["op_id"] == "zero-revenue"
    api.write_cells(stale, "Finance", [{"cell": SALES, "value": "5.00"}])
    api.refresh_sandbox(stale)
    api.commit_sandbox(stale, keep_mine=True)  # did not spread Revenue, so must not replace its pattern
    later = api.create_sandbox()["sandbox"]
    api.write_cells(later, "Finance", [{"cell": REVENUE, "value": "900.00"}], spread="last_pattern")
    assert (value(api, SALES, later), value(api, SERVICES, later)) == ("600.00", "300.00")
    assert_matches_oracle(api, api.sandboxes[later].engine)


def test_a_refreshed_sandbox_keeps_its_own_patterns(api):
    mine = api.create_sandbox()["sandbox"]
    api.write_cells(mine, "Finance", [{"cell": REVENUE, "value": "0"}], spread="proportional")
    other = api.create_sandbox()["sandbox"]
    api.write_cells(other, "Finance", [{"cell": {**SALES, "Time": "Feb"}, "value": "1.00"}])
    api.commit_sandbox(other)  # the base moves on
    api.refresh_sandbox(mine)
    api.write_cells(mine, "Finance", [{"cell": REVENUE, "value": "30.00"}], spread="last_pattern")
    assert (value(api, SALES, mine), value(api, SERVICES, mine)) == ("20.00", "10.00")


def test_write_without_a_sandbox_commits_in_one_step(api):
    cell = {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}
    out = api.write_cells(cube="Finance", cells=[{"cell": cell, "value": "1500.00"}], op_id="direct")
    assert out["committed_version"] == 1 and out["cells_changed"] == 1 and out["cells"][0]["value"] == "1500.00"
    assert api.version == 1 and not api.sandboxes and value(api, cell) == "1500.00"
    again = api.write_cells(cube="Finance", cells=[{"cell": cell, "value": "1.00"}], op_id="direct")
    assert again["replayed"] and api.version == 1  # a retry is not applied twice
    with pytest.raises(NiisaError):  # one bad cell: nothing is committed and no sandbox is left open
        api.write_cells(cube="Finance", cells=[{"cell": cell, "value": "2.00"},
                                               {"cell": {**cell, "Account": "Revenue"}, "value": "1.00"}])
    assert api.version == 1 and not api.sandboxes and value(api, cell) == "1500.00"


def test_describe_model_outlines_small_hierarchies(api):
    dims = {d["name"]: d for d in api.describe_model()["dimensions"]}
    outline = next(iter(dims["Account"]["outline"].values()))
    assert outline[0] and not outline[0].startswith(" ")
    assert any(line.strip().startswith("-") for line in outline)  # subtracted children are marked


def test_api_survives_pickling_after_sandboxes(api):
    """The eval harness pickles the Api between calls; a sandbox made after unpickling must still be a true copy."""
    import pickle
    sb = api.create_sandbox()["sandbox"]  # fills the deepcopy memo
    api.write_cells(sb, "Finance", [{"cell": {**LOCAL, "Account": "Sales", "Department": "Sales Dept"}, "value": "1500.00"}])
    api.commit_sandbox(sb)
    again = pickle.loads(pickle.dumps(api))
    assert api._shared and again._shared is None  # the id-keyed memo is never carried across a pickle
    before = value(again, {**LOCAL, "Account": "EBITDA", "Measure": "Reporting Amt"})
    sb2 = again.create_sandbox(revert_version=1)["sandbox"]
    assert value(again, {**LOCAL, "Account": "EBITDA", "Measure": "Reporting Amt"}, sandbox=sb2) != before
    assert value(again, {**LOCAL, "Account": "EBITDA", "Measure": "Reporting Amt"}) == before
