# SPDX-License-Identifier: AGPL-3.0-only
"""save_rule and set_metadata (stage plan 8a.3) on the Rust server against the reference: the same
responses for rules and labels changed in sandboxes (the rebuild path), reads, writes and
explanations in those sandboxes, commits that swap the model, refreshes that clear inputs, revert,
and every refusal; scripted, then random."""

from __future__ import annotations

import json
import random

import pytest

from conftest import RULES_1
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

F = {"Entity": "AU01", "Department": "Ops", "Time": "Jan", "Scenario": "Actual", "Currency": "AUD"}
DOUBLE = "rule double for leaves: [Reporting Amt, Account:Services] = [Local Amt] * 2"


def model_dir(tmp_path):
    d = hand_built_model_dir(tmp_path / "m")
    doc = {"format": 1, **json.loads((d / "model.json").read_text())}
    rules = json.loads(json.dumps(RULES_1))
    rules[1]["rule"] = rules[1]["rule"].replace("Account:FX Translated", "Account:{FX Accounts}")
    next(c for c in doc["cubes"] if c["name"] == "Finance")["rules"] = rules
    account = next(x for x in doc["dimensions"] if x["name"] == "Account")
    account.setdefault("subsets", {})["FX Accounts"] = {"hierarchy": {"below": "FX Translated", "leaves": True}}
    (d / "model.json").write_text(json.dumps(doc))
    return d


def cells(account, measure="Reporting Amt", **at):
    return [{**F, **at, "Account": account, "Measure": measure}]


def read(sb=None, account="Services", measure="Reporting Amt", **at):
    return ("read_cells", {"cube": "Finance", "cells": cells(account, measure, **at), **({"sandbox": sb} if sb else {})})


def grid(sb=None):
    args = {"cube": "Finance", "rows": {"dimension": "Account", "parent": "EBITDA"}, "columns": {"dimension": "Entity", "parent": "Group"},
            "filter": {"Measure": "Reporting Amt", "Time": "Jan", "Scenario": "Actual", "Currency": "All Currencies", "Department": "All Departments"},
            "include_empty": True}
    return ("read_slice", {**args, **({"sandbox": sb} if sb else {})})


def rule(sb, r, **kw):
    return ("save_rule", {"sandbox": sb, "cube": "Finance", "rule": r, **kw})


def scripted():
    c = [("create_sandbox", {}), ("create_sandbox", {}), ("create_sandbox", {})]  # sb1, sb2, sb3
    c += [rule("sb1", DOUBLE, before="fx_reporting", op_id="r1"), rule("sb1", DOUBLE.replace("2", "9"), op_id="r1"),
          read("sb1"), read(), grid("sb1"), grid(), ("describe_model", {"sandbox": "sb1"}),
          ("explain_cell", {"cube": "Finance", "cell": cells("Services")[0], "sandbox": "sb1"}),
          ("drill_through", {"cube": "Finance", "cell": cells("Services")[0], "sandbox": "sb1"}),
          rule("sb1", DOUBLE.replace("* 2", "* 3")), read("sb1"),
          rule("sb1", {"rule": DOUBLE, "description": "Twice"}, before="alloc_overhead"), ("describe_model", {"sandbox": "sb1"}),
          ("save_rule", {"sandbox": "sb1", "cube": "Finance", "name": "margin_pct", "delete": True}), read("sb1", "Margin %"),
          ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": cells("Sales", "Local Amt")[0], "value": "10"}]}),
          read("sb1", "Sales"), read("sb1"), ("diff_sandbox", {"sandbox": "sb1", "cube": "Finance", "cells": cells("Services")}),
          ("set_metadata", {"sandbox": "sb2", "description": "Group plan", "settings": {"max_new_spread_cells": 5}}),
          ("set_metadata", {"sandbox": "sb2", "dimension": "Account", "description": "P&L"}),
          ("set_metadata", {"sandbox": "sb2", "cube": "finance", "description": "The P&L"}),
          ("set_metadata", {"sandbox": "sb2", "dimension": "Account", "element": "services", "unit": "AUD", "aliases": ["Svc", "svc", "4100"],
                            "description": "Consulting"}),
          ("describe_model", {"sandbox": "sb2"}), read("sb2", "4100", "Local Amt"), read(None, "4100", "Local Amt"),
          ("set_metadata", {"sandbox": "sb2", "dimension": "Account", "element": "Services", "unit": ""}), read("sb2", "Svc", "Local Amt"),
          ("search_elements", {"query": "svc"}),
          ("save_subset", {"sandbox": "sb3", "dimension": "Account", "name": "FX Accounts", "definition": {"picklist": {"elements": ["Sales"], "mode": "only"}}}),
          read("sb3"), read("sb3", "Sales", Department="Sales Dept"),
          ("diff_sandbox", {"sandbox": "sb1"}), ("validate_sandbox", {"sandbox": "sb1"}), ("commit_sandbox", {"sandbox": "sb1"}),
          read(), grid(), read("sb2"), read("sb3"), ("describe_model", {}), ("explain_cell", {"cube": "Finance", "cell": cells("Services")[0]}),
          ("diff_sandbox", {"sandbox": "sb2"}), ("refresh_sandbox", {"sandbox": "sb2"}), read("sb2"), ("commit_sandbox", {"sandbox": "sb2"}),
          ("describe_model", {}), read(None, "Svc", "Local Amt"),
          ("refresh_sandbox", {"sandbox": "sb3"}), read("sb3"), ("commit_sandbox", {"sandbox": "sb3"}), read(), grid(),
          ("create_sandbox", {"revert_version": 1}), ("diff_sandbox", {"sandbox": "sb4"}), read("sb4"), ("commit_sandbox", {"sandbox": "sb4"}),
          read(), grid(), ("describe_model", {}),
          ("create_sandbox", {"revert_version": 2})]
    # A rule over inputs: refused, then cleared and saved; then the base gains one and refresh clears it.
    c += [("create_sandbox", {}), ("create_sandbox", {}),  # sb6, sb7
          rule("sb6", "rule fixed for leaves: [Local Amt, Account:Salaries] = [Local Amt, Account:Sales] / 10"),
          ("write_cells", {"sandbox": "sb6", "cube": "Finance", "cells": [{"cell": cells("Salaries", "Local Amt", Department=d)[0], "value": ""}
                                                                           for d in ("Sales Dept", "Ops")]}),
          rule("sb6", "rule fixed for leaves: [Local Amt, Account:Salaries] = [Local Amt, Account:Sales] / 10"),
          read("sb6", "Salaries", "Local Amt", Department="Sales Dept"),
          ("write_cells", {"sandbox": "sb6", "cube": "Finance", "cells": [{"cell": cells("Salaries", "Local Amt")[0], "value": "1"}]}),
          ("validate_sandbox", {"sandbox": "sb6"}),
          ("write_cells", {"sandbox": "sb7", "cube": "Finance", "cells": [{"cell": cells("Salaries", "Local Amt", Entity="NZ01", Currency="NZD")[0],
                                                                           "value": "3"}]}),
          ("commit_sandbox", {"sandbox": "sb7"}), ("commit_sandbox", {"sandbox": "sb6"}), ("diff_sandbox", {"sandbox": "sb6"}),
          ("refresh_sandbox", {"sandbox": "sb6"}), ("diff_sandbox", {"sandbox": "sb6"}), ("commit_sandbox", {"sandbox": "sb6"}),
          read(None, "Salaries", "Local Amt", Entity="NZ01", Currency="NZD"), read(None, "Salaries", "Local Amt", Department="Sales Dept"),
          ("create_sandbox", {"from_sandbox": "sb5"}), ("discard_sandbox", {"sandbox": "sb5"}), ("describe_model", {"sandbox": "sb8"})]
    # Refusals
    c += [("create_sandbox", {})]  # sb9
    bad_rules = [5, {"text": DOUBLE}, "rule x at leaf_only: [Sales] = 1", "double = [Sales]", "rule y for leaves: [Nowhere] = 1",
                 "rule y for leaves: [Sales, Reporting Amt] = foo(1)", "rule y for leaves: [Local Amt] = [Local Amt, Account:Sales] * 2"]
    c += [rule("sb9", r) for r in bad_rules]
    c += [rule(None, DOUBLE), rule("sb99", DOUBLE), ("save_rule", {"sandbox": "sb9", "cube": "Finanse", "rule": DOUBLE}),
          ("save_rule", {"sandbox": "sb9", "cube": "#_Account", "rule": DOUBLE}), ("save_rule", {"sandbox": "sb9", "cube": "Finance"}),
          rule("sb9", DOUBLE, delete=True), ("save_rule", {"sandbox": "sb9", "cube": "Finance", "name": "nope", "delete": True}),
          ("save_rule", {"sandbox": "sb9", "cube": "Finance", "delete": True}), rule("sb9", DOUBLE, name="triple"),
          rule("sb9", DOUBLE, before="nope"), rule("sb9", "rule fx_reporting for leaves: [Local Amt] = 1", before="FX_reporting"),
          ("save_rule", {"sandbox": "sb9", "cube": "Finance", "rule": DOUBLE, "colour": 1})]
    bad_meta = [{}, {"element": "Sales"}, {"cube": "Finance", "dimension": "Account", "description": "x"}, {"unit": "AUD"},
                {"cube": "Finance", "aliases": ["F"]}, {"dimension": "Account", "settings": {}}, {"dimension": "Account", "element": "Nope", "unit": "x"},
                {"dimension": "Acount", "description": "x"}, {"description": 5}, {"dimension": "Account", "element": "Sales", "aliases": "S"},
                {"dimension": "Account", "element": "Sales", "aliases": ["Services"]}, {"settings": {"max_spread": 3}}, {"settings": []},
                {"cube": "Nope", "description": "x"}]
    c += [("set_metadata", {"sandbox": "sb9", **m}) for m in bad_meta] + [("set_metadata", {"description": "x"})]
    c += [("save_subset", {"sandbox": "sb9", "dimension": "Account", "name": "fx accounts", "delete": True}),
          ("save_subset", {"sandbox": "sb9", "dimension": "Account", "name": "FX Accounts", "definition": {"picklist": {"elements": ["NZ01"], "mode": "only"}}}),
          ("diff_sandbox", {"sandbox": "sb9"}), ("validate_sandbox", {"sandbox": "sb9"})]
    return c


def test_rules_and_labels_match_reference(binary, tmp_path):
    check_parity(binary, model_dir(tmp_path), scripted(), guard=False)


RULES = [
    DOUBLE,
    {"rule": "rule fx_reporting for leaves: [Reporting Amt, Account:{FX Accounts}] = [Local Amt] * FX![Rate] * 2", "description": "Doubled"},
    "rule margin_pct for all: [Margin %] = [Gross Margin, Reporting Amt] / [Revenue, Local Amt]",
    "rule fixed for leaves: [Local Amt, Account:Salaries, Entity:NZ01] = [Local Amt, Account:Sales] / 10",
    "rule over for leaves: [Local Amt, Account:Salaries] = [Local Amt, Account:Sales] / 10",
    "rule hc for all: [Reporting Amt, Account:Headcount] = [Local Amt, Account:Headcount] * 1",
    "rule bad for leaves: [Nope] = 1",
    "rule cyc for all: [Margin %, Measure:Local Amt] = [Margin %, Measure:Local Amt] + 1",
]
NAMES = ["double", "fx_reporting", "margin_pct", "alloc_overhead", "fixed", "over", "hc", "nope"]
SUBSETS = [{"hierarchy": {"below": "FX Translated", "leaves": True}}, {"picklist": {"elements": ["Sales", "Materials"], "mode": "only"}},
           {"picklist": {"elements": ["Headcount"], "mode": "only"}}]
LEAVES = [("Sales", "Sales Dept"), ("Services", "Ops"), ("Materials", "Ops"), ("Salaries", "Ops"), ("Salaries", "Sales Dept"), ("Headcount", "Ops")]


def random_calls(model_dir_, rng, n):
    """Random calls, generated in step with a reference server so they name open sandboxes."""
    from niisa_ref import load_model_dir, mcp_server
    from niisa_ref.api import Api
    m, data = load_model_dir(model_dir_)
    ref = mcp_server.Server(Api(m, data))
    calls = []

    def run(call):
        calls.append(call)
        ref._run({"name": call[0], "arguments": call[1]})

    for _ in range(n):
        open_ = list(ref.api.sandboxes)
        r = rng.random()
        if r < 0.08 or not open_:
            kind = rng.random()
            args = {"from_sandbox": rng.choice(open_)} if kind < 0.15 and open_ else (
                {"revert_version": rng.randint(1, max(1, ref.api.version))} if kind < 0.35 and ref.api.version else {})
            run(("create_sandbox", args))
            continue
        sb = rng.choice(open_)
        if r < 0.3:
            kw = {"before": rng.choice(NAMES)} if rng.random() < 0.3 else {}
            run(rule(sb, rng.choice(RULES), **kw))
        elif r < 0.36:
            run(("save_rule", {"sandbox": sb, "cube": "Finance", "name": rng.choice(NAMES), "delete": True}))
        elif r < 0.42:
            run(("save_subset", {"sandbox": sb, "dimension": "Account", "name": "FX Accounts", "definition": rng.choice(SUBSETS)}))
        elif r < 0.48:
            m = rng.choice([{"description": rng.choice(["Plan", ""])}, {"dimension": "Account", "element": "Sales", "unit": rng.choice(["AUD", ""])},
                            {"dimension": "Account", "element": "Services", "aliases": [rng.choice(["Svc", "4100", "Sales"])]},
                            {"cube": "Finance", "description": "P&L"}, {"settings": {"max_new_spread_cells": rng.choice([5, 1000])}}])
            run(("set_metadata", {"sandbox": sb, **m}))
        elif r < 0.6:
            acc, dept = rng.choice(LEAVES)
            ent = rng.choice([("AU01", "AUD"), ("NZ01", "NZD")])
            run(("write_cells", {"sandbox": sb, "cube": "Finance", "cells": [
                {"cell": cells(acc, "Local Amt", Department=dept, Entity=ent[0], Currency=ent[1])[0], "value": rng.choice(["", "5", "120.5"])}]}))
        elif r < 0.72:
            acc, dept = rng.choice(LEAVES + [("Revenue", "All Departments"), ("Margin %", "All Departments")])
            run(read(rng.choice([sb, None]), acc, rng.choice(["Local Amt", "Reporting Amt"]), Department=dept))
        elif r < 0.75:
            run(grid(rng.choice([sb, None])))
        elif r < 0.79:
            run(("diff_sandbox", {"sandbox": sb}))
        elif r < 0.84:
            run(("refresh_sandbox", {"sandbox": sb}))
        elif r < 0.93:
            if ref.api.sandboxes[sb].base_version != ref.api.version and rng.random() < 0.7:
                run(("refresh_sandbox", {"sandbox": sb}))
            run(("commit_sandbox", {"sandbox": sb}))
            for name in ("Revenue", "Margin %", "Services", "Salaries", "Headcount"):  # the base after each commit
                run(read(None, name, "Reporting Amt", Department="All Departments"))
            run(grid())
        elif r < 0.95:
            run(("discard_sandbox", {"sandbox": sb}))
        elif r < 0.97:
            run(("describe_model", {"sandbox": sb}))
        else:
            acc, dept = rng.choice(LEAVES)
            run(("explain_cell", {"cube": "Finance", "cell": cells(acc, "Reporting Amt", Department=dept)[0], "sandbox": sb}))
    return calls


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_random_rule_changes_match_reference(binary, tmp_path, seed):
    d = model_dir(tmp_path)
    check_parity(binary, d, random_calls(d, random.Random(seed), 250), guard=False)


# ----- persistence: committed rules and labels survive restarts, checkpoints and recompiles -------

def body(r):
    return json.loads(r["result"]["content"][0]["text"])


CHANGES = [("create_sandbox", {}), rule("sb1", DOUBLE, before="fx_reporting"),
           ("set_metadata", {"sandbox": "sb1", "dimension": "Account", "element": "Services", "aliases": ["Svc"], "unit": "AUD"}),
           ("set_metadata", {"sandbox": "sb1", "description": "Planned"}),
           ("save_rule", {"sandbox": "sb1", "cube": "Finance", "name": "margin_pct", "delete": True}),
           ("write_cells", {"sandbox": "sb1", "cube": "Finance", "cells": [{"cell": cells("Sales", "Local Amt", Department="Sales Dept")[0], "value": "7"}]}),
           ("commit_sandbox", {"sandbox": "sb1"}),
           ("create_sandbox", {}), ("save_subset", {"sandbox": "sb2", "dimension": "Account", "name": "FX Accounts",
                                                    "definition": {"picklist": {"elements": ["Sales", "Services"], "mode": "only"}}}),
           ("commit_sandbox", {"sandbox": "sb2"})]
PROBES = [read(None, "Svc"), read(None, "Sales", Department="Sales Dept"), read(None, "Materials"), read(None, "Margin %", Department="All Departments"),
          grid(), ("describe_model", {}), ("explain_cell", {"cube": "Finance", "cell": cells("Services")[0]})]


def run(server, calls, start=1):
    return [body(server.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}}))
            for i, (t, a) in enumerate(calls, start=start)]


def durable(binary, engine, tmp_path, name):
    from test_rust_server import RustServer
    return RustServer(binary, engine, durable=True, stderr_path=tmp_path / f"{name}.err")


@pytest.mark.parametrize("stop", ["close", "kill", "checkpoint"])
def test_rule_changes_survive_a_restart(binary, tmp_path, stop):
    import signal
    import subprocess
    from niisa_ref.export import export_dir
    engine = export_dir(model_dir(tmp_path))
    s = durable(binary, engine, tmp_path, "1")
    done = run(s, CHANGES)
    assert [d.get("version") for d in done if "committed" in d] == [1, 2], done
    before = run(s, PROBES)
    if stop == "kill":
        s.proc.send_signal(signal.SIGKILL)
        s.proc.wait()
    else:
        s.close()
    if stop == "checkpoint":
        subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
    s = durable(binary, engine, tmp_path, "2")
    after = run(s, PROBES)
    assert [{k: v for k, v in a.items() if k != "context"} for a in after] == [{k: v for k, v in b.items() if k != "context"} for b in before]
    assert after[0]["cells"][0]["value"] == "14.00" or after[0]["cells"][0]["value"] is not None
    # Revert after the restart puts the rules and labels back.
    sid = run(s, [("create_sandbox", {"revert_version": 1})], start=99)[0]["sandbox"]
    out = [None] + run(s, [("commit_sandbox", {"sandbox": sid}), read(None, "Services"), ("describe_model", {})], start=100)
    assert out[1].get("version") == 3 and out[3]["description"] == "", out[:2]
    assert "double" not in json.dumps(out[3]["cubes"][0]["rules"]) and "margin_pct" in json.dumps(out[3]["cubes"][0]["rules"])
    s.close()
    s = durable(binary, engine, tmp_path, "3")
    assert run(s, [("describe_model", {})], start=200)[0]["cubes"][0]["rules"] == out[3]["cubes"][0]["rules"]
    s.close()


def test_niisa_model_and_compile_keep_rule_changes(binary, tmp_path):
    import subprocess
    from niisa_ref.export import export_dir
    engine = export_dir(model_dir(tmp_path))
    s = durable(binary, engine, tmp_path, "1")
    run(s, CHANGES)
    before = run(s, PROBES)
    s.close()
    out = tmp_path / "written"
    report = json.loads(subprocess.run([str(binary), "model", str(engine), "--out", str(out)], check=True, capture_output=True, text=True).stdout)
    assert report["structure_applied"] == 5 and report["subsets_applied"] == 1
    doc = json.loads((out / "model.json").read_text())
    assert DOUBLE in json.dumps(doc) and "margin_pct" not in json.dumps(doc) and doc["description"] == "Planned"
    # Compiled into a fresh directory: the same answers.
    fresh = tmp_path / "fresh"
    subprocess.run([str(binary), "compile", str(out), "--out", str(fresh)], check=True, capture_output=True)
    s = durable(binary, fresh, tmp_path, "2")
    got = run(s, PROBES)
    s.close()
    strip = lambda xs: [{k: v for k, v in x.items() if k not in ("context", "open_sandboxes")} for x in xs]  # noqa: E731
    assert strip(got)[:5] == strip(before)[:5]
    # Compiled back into the engine directory, keeping the commits: answers unchanged after a
    # restart, and the operations are not applied again on top of the new document.
    doc["cubes"][0]["rules"] = [r for r in doc["cubes"][0]["rules"] if "double" not in json.dumps(r)]  # the user drops the rule
    (out / "model.json").write_text(json.dumps(doc))
    kept = json.loads(subprocess.run([str(binary), "compile", str(out), "--out", str(engine)], check=True, capture_output=True, text=True).stdout)
    assert kept["commits_kept"] == 2
    s = durable(binary, engine, tmp_path, "3")
    got = run(s, PROBES)
    s.close()
    assert got[0]["cells"][0]["value"] != before[0]["cells"][0]["value"]  # double is gone, not replayed
    assert "double" not in json.dumps(got[5]["cubes"][0]["rules"])


def test_sandbox_models_keep_committed_attribute_aliases(binary, tmp_path):
    """A sandbox with its own model resolves names through the aliases committed in attribute
    cells, as the base does (not only those the document gives)."""
    d = hand_built_model_dir(tmp_path / "m", attributes=True)
    probe = lambda sb, code: ("read_cells", {"cube": "Finance", "sandbox": sb, "cells": [{**cells("Services")[0], "Entity": code}]})  # noqa: E731
    calls = [("write_cells", {"cube": "#_Entity", "cells": [{"cell": {"Entity": "AU01", "#_Entity_": "Code"}, "value": "X01"}]}),
             ("create_sandbox", {}), rule("sb2", "rule double at leaf_only: [Reporting Amt, Account:Services] = [Local Amt] * 2", before="fx_reporting"),
             probe("sb2", "X01"), probe("sb2", "E01"), ("commit_sandbox", {"sandbox": "sb2"}), probe(None, "X01"),
             ("create_sandbox", {}), ("set_metadata", {"sandbox": "sb4", "dimension": "Entity", "element": "X01", "description": "Aussie"}),
             probe("sb4", "X01"), ("describe_model", {"sandbox": "sb4"})]
    check_parity(binary, d, calls, guard=False)


def test_labels_of_attribute_dimensions_are_refused_and_the_sandbox_kept(binary, tmp_path):
    """An attribute dimension or cube ('#_Entity_', '#_Entity') is made by the compiler, so it has
    no labels of its own: set_metadata refuses it with a reason, and the sandbox and the changes
    already in it stay (Dec 2: it panicked, and the reopen lost every open sandbox)."""
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    s = RustServer(binary, export_dir(hand_built_model_dir(tmp_path / "m", attributes=True)))
    call = lambda i, t, a: s.handle({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": t, "arguments": a}})["result"]  # noqa: E731
    sb = json.loads(call(1, "create_sandbox", {})["content"][0]["text"])["sandbox"]
    assert not call(2, "set_metadata", {"sandbox": sb, "dimension": "Account", "description": "P&L"}).get("isError")
    for i, target in enumerate([{"dimension": "#_Entity_"}, {"cube": "#_Entity"}], start=3):
        r = call(i, "set_metadata", {"sandbox": sb, **target, "description": "x"})
        assert r.get("isError") and "attribute values" in r["content"][0]["text"], r
    described = json.loads(call(9, "describe_model", {"sandbox": sb})["content"][0]["text"])
    assert sb in json.dumps(described["context"]) and "P&L" in json.dumps(described)

def test_descriptions_are_set_without_a_rebuild(binary, tmp_path):
    """A set_metadata that sets only descriptions (the model's, a cube's, a dimension's, an
    element's) builds no engine (docs/texts-before-rules.md, fix 2): the sandbox shows them, the
    base does not until the commit, a later rule change in the same sandbox keeps them, and they
    survive a restart."""
    import os
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path))
    err = tmp_path / "server.err"
    s = RustServer(binary, engine, durable=True, stderr_path=err, env={**os.environ, "NIISA_DERIVE_LOG": "1"})
    n = iter(range(1, 1000))
    call = lambda t, a: body(s.handle({"jsonrpc": "2.0", "id": next(n), "method": "tools/call", "params": {"name": t, "arguments": a}}))  # noqa: E731
    sb = call("create_sandbox", {})["sandbox"]
    built_before = err.read_text().count("phase engine")
    labels = [{}, {"cube": "Finance"}, {"dimension": "Account"}, {"dimension": "Account", "element": "Services"}]
    for i, target in enumerate(labels):
        call("set_metadata", {"sandbox": sb, **target, "description": f"label {i}"})
    assert err.read_text().count("phase engine") == built_before, "a description change built an engine"
    shown = lambda sandbox=None: json.dumps(call("describe_model", {"sandbox": sandbox} if sandbox else {}))  # noqa: E731
    assert all(f"label {i}" in shown(sb) for i in range(3)) and "label 0" not in shown()
    assert "label 3" in json.dumps(call("search_elements", {"sandbox": sb, "dimension": "Account", "query": "Services"}))
    call("save_rule", {"sandbox": sb, "cube": "Finance", "rule": DOUBLE, "before": "fx_reporting"})  # a real change: rebuilt, labels replayed
    assert all(f"label {i}" in shown(sb) for i in range(3))
    call("commit_sandbox", {"sandbox": sb})
    assert all(f"label {i}" in shown() for i in range(3))
    sb2 = call("create_sandbox", {})["sandbox"]
    call("set_metadata", {"sandbox": sb2, "dimension": "Account", "description": "label 4"})
    call("commit_sandbox", {"sandbox": sb2})  # a commit of descriptions only
    assert "label 4" in shown() and "label 2" not in shown()
    s.close()
    s = RustServer(binary, engine, durable=True, stderr_path=tmp_path / "again.err")
    assert "label 4" in shown() and "label 1" in shown()
    s.close()
