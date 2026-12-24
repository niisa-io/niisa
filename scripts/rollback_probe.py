# SPDX-License-Identifier: AGPL-3.0-only
# Remodelling probe: drives the niisa release binary ONLY through agent (MCP) tools, as an agent would,
# on a fresh model in a scratch folder. Prints each step: OK/ERR, and a short answer, plus CHECK lines
# comparing values with what a modeller would expect.
# usage: python3 remodel_probe.py BIN FOLDER
import json, shutil, subprocess, sys
from pathlib import Path

BIN, FOLDER = sys.argv[1], Path(sys.argv[2])
shutil.rmtree(FOLDER, ignore_errors=True); FOLDER.mkdir(parents=True)
M = "probe"
fails = []


class Srv:
    def __init__(self):
        self.p = subprocess.Popen([BIN, "serve", str(FOLDER), "--models"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=open(FOLDER.parent / "probe-server.err", "a"), text=True)
        self.i = 0

    def raw(self, tool, args):
        self.i += 1
        if tool != "create_model":
            args = {"model": M, **args}
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError(f"SERVER DIED during {tool} {args}")
        r = json.loads(line); res = r.get("result", {})
        text = "\n".join(c.get("text", "") for c in res.get("content", []))
        err = bool("error" in r or res.get("isError"))
        try:
            body = json.loads(text)
        except Exception:
            body = text or r.get("error")
        return err, body

    def stop(self):
        self.p.stdin.close(); self.p.wait(timeout=60)


S = Srv()


def short(x, n=260):
    s = x if isinstance(x, str) else json.dumps(x)
    return s[:n]


def call(label, tool, args, expect_ok=True):
    err, body = S.raw(tool, args)
    tag = "ERR" if err else "ok "
    flag = "" if err != expect_ok else ""
    if err == expect_ok:  # an error where ok expected, or ok where a refusal expected
        flag = "   <<< UNEXPECTED"
        fails.append(f"{label}: {tool} {'failed' if err else 'was not refused'}: {short(body, 400)}")
    print(f"  [{tag}] {label}: {tool} -> {short(body)}{flag}")
    return body if not err else None


def sb(name):
    b = call(f"open {name}", "create_sandbox", {"name": name})
    return b["sandbox"] if b else None


def val(cube, cell, sandbox=None):
    a = {"cube": cube, "cells": [cell]}
    if sandbox:
        a["sandbox"] = sandbox
    err, body = S.raw("read_cells", a)
    if err:
        return f"ERR {short(body, 200)}"
    return body["cells"][0].get("value")


def check(label, got, want):
    ok = str(got) == str(want) or (got not in (None, "") and want not in (None, "") and _num(got) == _num(want))
    print(f"  CHECK {label}: got {got!r} want {want!r}" + ("" if ok else "   <<< WRONG"))
    if not ok:
        fails.append(f"CHECK {label}: got {got!r} want {want!r}")


def _num(x):
    try:
        return round(float(str(x).replace(",", "")), 6)
    except Exception:
        return x


def restart(label):
    global S
    S.stop(); S = Srv()
    S.raw("describe_model", {})
    print(f"  -- server restarted ({label})")


def C(**kw):
    base = {"Version": "Budget", "Product": "P1", "Month": "Jan", "Measure": "Qty"}
    base.update(kw)
    return base


def section(t):
    print(f"\n=== {t}")


# ---------------------------------------------------------------- setup
section("setup: a small sales model built through MCP")
call("model", "create_model", {"name": M, "description": "remodelling probe"})
s = sb("build")
call("dim", "add_dimension", {"sandbox": s, "dimension": {"name": "Version", "description": "v", "hierarchies": {}, "elements": {"Actual": {}, "Budget": {}}}})
call("dim", "add_dimension", {"sandbox": s, "dimension": {"name": "Product", "description": "p", "hierarchies": {"Products": [
    "All Products", "  Group A", "    P1", "    P2", "  P3"]}}})
call("dim", "add_dimension", {"sandbox": s, "dimension": {"name": "Month", "description": "m", "hierarchies": {"Months": ["Q1", "  Jan", "  Feb", "  Mar"]}}})
call("dim", "add_dimension", {"sandbox": s, "dimension": {"name": "Measure", "description": "measures", "hierarchies": {},
                                                            "elements": {"Qty": {}, "Price": {"type": "fixed(2)"}, "Revenue": {}, "Note": {}}}})
call("cube", "add_cube", {"sandbox": s, "cube": {"name": "Sales", "description": "sales", "dimensions": ["Version", "Product", "Month", "Measure"], "type_dimensions": ["Measure"],
                                                  "rules": ["rule rev for leaves: [Measure:Revenue] = [Measure:Qty] * [Measure:Price]"]}})
call("commit", "commit_sandbox", {"sandbox": s})
cells = []
for p, q in (("P1", 10), ("P2", 20), ("P3", 30)):
    for m in ("Jan", "Feb", "Mar"):
        cells.append({"cell": C(Product=p, Month=m), "value": str(q)})
        cells.append({"cell": C(Product=p, Month=m, Measure="Price"), "value": "1.50"})
call("data", "write_cells", {"cube": "Sales", "cells": cells})
check("All Products Q1 Qty", val("Sales", C(Product="All Products", Month="Q1")), 180)
check("Group A Q1 Revenue", val("Sales", C(Product="Group A", Month="Q1", Measure="Revenue")), 135)

def ver():
    return S.raw("describe_model", {})[1]["context"]["base_version"]
def revert(label, v, expect_ok=True):
    err, b = S.raw("create_sandbox", {"name": "rv" + str(v), "revert_version": v})
    print(f"  [{'ERR' if err else 'ok '}] {label}: revert_version {v} -> {short(b, 500)}")
    if err:
        if expect_ok: fails.append(f"{label}: {short(b,300)}")
        return
    call(label + " diff", "diff_sandbox", {"sandbox": b["sandbox"]})
    call(label + " commit", "commit_sandbox", {"sandbox": b["sandbox"]}, expect_ok=expect_ok)

section("RB1 revert a rename after later writes under the new name")
s = sb("rn"); call("rename P1->Widget", "rename", {"sandbox": s, "kind": "element", "dimension": "Product", "from": "P1", "to": "Widget"}); call("commit", "commit_sandbox", {"sandbox": s})
v_rename = ver()
call("write Widget Feb 55", "write_cells", {"cube": "Sales", "cells": [{"cell": C(Product="Widget", Month="Feb"), "value": "55"}]})
revert("undo rename", v_rename)
check("P1 Feb after undoing rename", val("Sales", C(Month="Feb")), 55)

section("RB2 revert a type widening after a 4-decimal write")
s = sb("ty"); call("widen", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Price", "type": "fixed(4)"}); call("commit", "commit_sandbox", {"sandbox": s})
v_type = ver()
call("write 1.2345", "write_cells", {"cube": "Sales", "cells": [{"cell": C(Measure="Price"), "value": "1.2345"}]})
revert("undo widen (later value has 4 decimals)", v_type, expect_ok=False)
print("  Price now:", val("Sales", C(Measure="Price")))

section("RB3 revert adding a cube that later got data and a rule reading it")
s = sb("ac"); call("add cube Plan", "add_cube", {"sandbox": s, "cube": {"name": "Plan", "description": "x", "dimensions": ["Product", "Month"]}}); call("commit", "commit_sandbox", {"sandbox": s})
v_cube = ver()
call("write Plan", "write_cells", {"cube": "Plan", "cells": [{"cell": {"Product": "P1", "Month": "Jan"}, "value": "9"}]})
s = sb("rl"); call("rule reading Plan", "save_rule", {"sandbox": s, "cube": "Sales", "rule": "rule fromplan for leaves: [Measure:Note] = Plan![]"}); call("commit", "commit_sandbox", {"sandbox": s})
revert("undo add cube (a later rule reads it)", v_cube, expect_ok=False)

section("RB4 roll the model back to version 2 by reverting every later version, newest first")
top = ver(); print("  at version", top)
for v in range(top, 2, -1):
    revert(f"undo v{v}", v)
check("P1 Jan Qty back to the start", val("Sales", C()), 10)
err, d = S.raw("describe_model", {}); print("  cubes now:", [c["name"] for c in d.get("cubes", [])], "Product outline:", [x for x in d["dimensions"] if x["name"]=="Product"][0].get("outline"))
restart("after rollback")
check("after restart", val("Sales", C()), 10)
S.stop(); print("\n=== SUMMARY:", len(fails)); [print(" -", f) for f in fails]
