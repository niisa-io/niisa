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


section("T1 type change then write in the SAME sandbox")
s = sb("t1")
call("widen Price", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Price", "type": "fixed(4)"})
call("write 4 decimals, same sandbox", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Measure="Price"), "value": "1.2345"}]})
err, d = S.raw("describe_model", {"sandbox": s, "dimension": "Measure"}); print("  sandbox sees Measure:", short(d, 400))
call("commit", "commit_sandbox", {"sandbox": s})
call("write 4 decimals to base after commit", "write_cells", {"cube": "Sales", "cells": [{"cell": C(Measure="Price"), "value": "1.2345"}]})
s = sb("t1b")
call("write 4 decimals in a NEW sandbox after commit", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Measure="Price", Month="Feb"), "value": "1.2346"}]})
call("commit", "commit_sandbox", {"sandbox": s})
check("Feb price", val("Sales", C(Measure="Price", Month="Feb")), "1.2346")
s = sb("t1c")
call("Note -> text", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Note", "type": "text"})
call("write text same sandbox", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Measure="Note"), "value": "hello"}]})
call("discard", "discard_sandbox", {"sandbox": s})

section("T2 a rule target becomes text: is it caught before commit?")
s = sb("t2")
call("Revenue -> text", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Revenue", "type": "text"})
call("validate", "validate_sandbox", {"sandbox": s}, expect_ok=False)
call("commit (should be refused)", "commit_sandbox", {"sandbox": s}, expect_ok=False)
check("Revenue still a number", val("Sales", C(Measure="Revenue")), 15)

section("T3 two sandboxes rename the same element differently")
a = sb("ra"); b = sb("rb")
call("A P2 -> G1", "rename", {"sandbox": a, "kind": "element", "dimension": "Product", "from": "P2", "to": "G1"})
call("B P2 -> G2", "rename", {"sandbox": b, "kind": "element", "dimension": "Product", "from": "P2", "to": "G2"})
call("A commit", "commit_sandbox", {"sandbox": a})
call("B commit", "commit_sandbox", {"sandbox": b}, expect_ok=False)
err, d = S.raw("describe_model", {"dimension": "Product"}); print("  Product now:", short(d, 500))
for n in ("P2", "G1", "G2"):
    print("  ", n, val("Sales", C(Product=n)))

section("T4 writer opened before a rename commits WITHOUT refreshing")
w = sb("w")
call("W writes P1 Feb", "write_cells", {"sandbox": w, "cube": "Sales", "cells": [{"cell": C(Month="Feb"), "value": "77"}]})
r = sb("r")
call("rename P1 -> Widget", "rename", {"sandbox": r, "kind": "element", "dimension": "Product", "from": "P1", "to": "Widget"})
call("rename cube Sales -> Orders", "rename", {"sandbox": r, "kind": "cube", "from": "Sales", "to": "Orders"})
call("commit", "commit_sandbox", {"sandbox": r})
call("W commit, no refresh", "commit_sandbox", {"sandbox": w})
check("Widget Feb", val("Orders", C(Product="Widget", Month="Feb")), 77)

section("T5 delete then re-add under the same name: element, attribute, cube, dimension")
s = sb("t5")
call("delete element P3", "delete_element", {"sandbox": s, "dimension": "Product", "element": "P3"})
call("commit", "commit_sandbox", {"sandbox": s})
s = sb("t5b")
call("re-add element P3", "add_elements", {"sandbox": s, "dimension": "Product", "under": "All Products", "elements": ["P3"]})
call("commit", "commit_sandbox", {"sandbox": s})
check("re-added P3 is empty", val("Orders", C(Product="P3")), None)
s = sb("t5c")
call("add attribute Colour", "add_attribute", {"sandbox": s, "dimension": "Product", "name": "Colour", "kind": "text"})
call("commit", "commit_sandbox", {"sandbox": s})
s = sb("t5d")
call("delete attribute Colour", "delete_attribute", {"sandbox": s, "dimension": "Product", "attribute": "Colour"})
call("commit", "commit_sandbox", {"sandbox": s})
s = sb("t5e")
call("re-add attribute Colour", "add_attribute", {"sandbox": s, "dimension": "Product", "name": "Colour", "kind": "text"})
call("commit", "commit_sandbox", {"sandbox": s})
s = sb("t5f")
call("delete cube Orders", "delete_cube", {"sandbox": s, "cube": "Orders"})
call("commit", "commit_sandbox", {"sandbox": s})
del_v = S.raw("describe_model", {})[1].get("context", {}).get("base_version")
print("  version after delete:", del_v)
s = sb("t5g")
call("re-add cube Orders (same name)", "add_cube", {"sandbox": s, "cube": {"name": "Orders", "description": "x", "dimensions": ["Version", "Product", "Month", "Measure"]}})
call("discard", "discard_sandbox", {"sandbox": s})
s = sb("t5h")
call("rename some other cube TO the deleted name? (make one first)", "add_cube", {"sandbox": s, "cube": {"name": "Tmp", "description": "x", "dimensions": ["Product", "Month"]}})
call("rename Tmp -> Orders", "rename", {"sandbox": s, "kind": "cube", "from": "Tmp", "to": "Orders"})
call("discard", "discard_sandbox", {"sandbox": s})

section("T6 revert the cube delete (revert_version)")
s = S.raw("create_sandbox", {"name": "rv", "revert_version": del_v})
print("  revert sandbox:", short(s, 400))
if not s[0]:
    call("commit revert", "commit_sandbox", {"sandbox": s[1]["sandbox"]})
    check("Orders back, Widget Feb", val("Orders", C(Product="Widget", Month="Feb")), 77)

S.stop()
print("\n=== SUMMARY:", len(fails), "unexpected")
for f in fails:
    print(" -", f)
