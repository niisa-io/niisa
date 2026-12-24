# SPDX-License-Identifier: AGPL-3.0-only
# Remodelling probe: drives the niisa release binary ONLY through agent (MCP) tools, as an agent would,
# on a fresh model in a scratch folder. Prints each step: OK/ERR, and a short answer, plus CHECK lines
# comparing values with what a modeller would expect.
# usage: python3 scripts/remodel_probe.py BIN FOLDER (FOLDER is emptied first). remodel_probe2.py and
# rollback_probe.py share its setup: element types, renames beside open sandboxes, delete and re-add, revert. To become
# tests/test_rust_remodel_agent.py (docs/cube-restructure.md).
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

# ---------------------------------------------------------------- element remodelling
section("E1 cell type: widen Price fixed(2) -> fixed(4)")
s = sb("e1")
call("widen", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Price", "type": "fixed(4)"})
call("4 decimals", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Measure="Price"), "value": "1.2345"}]})
check("Price in sandbox", val("Sales", C(Measure="Price"), s), "1.2345")
call("commit", "commit_sandbox", {"sandbox": s})
check("Price in base", val("Sales", C(Measure="Price")), "1.2345")

section("E2 narrow Price fixed(4) -> fixed(2): refused, then with round")
s = sb("e2")
call("narrow (refused)", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Price", "type": "fixed(2)"}, expect_ok=False)
call("narrow round", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Price", "type": "fixed(2)", "round": True})
call("commit", "commit_sandbox", {"sandbox": s})
check("Price rounded", val("Sales", C(Measure="Price")), "1.23")

section("E3 numeric <-> text (Note measure)")
call("note number", "write_cells", {"cube": "Sales", "cells": [{"cell": C(Measure="Note"), "value": "42"}]})
s = sb("e3")
call("to text", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Note", "type": "text"})
check("Note as text", val("Sales", C(Measure="Note"), s), "42")
call("write text", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Measure="Note", Product="P2"), "value": "launch delayed"}]})
call("commit", "commit_sandbox", {"sandbox": s})
check("Note text in base", val("Sales", C(Measure="Note", Product="P2")), "launch delayed")
s = sb("e3b")
call("back to number (refused: text not a number)", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Note", "type": "fixed(0)"}, expect_ok=False)
call("back to number, clear", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Note", "type": "fixed(0)", "clear": True})
call("commit", "commit_sandbox", {"sandbox": s})
check("Note P1 number again", val("Sales", C(Measure="Note")), 42)

section("E4 weight: P2 counts negative in Group A")
s = sb("e4")
call("reweight", "move_element", {"sandbox": s, "dimension": "Product", "element": "P2", "from": "Group A", "to": "Group A", "weight": -1})
call("commit", "commit_sandbox", {"sandbox": s})
check("Group A Jan Qty = 10 - 20", val("Sales", C(Product="Group A")), -10)
s = sb("e4b")
call("weight back", "move_element", {"sandbox": s, "dimension": "Product", "element": "P2", "from": "Group A", "to": "Group A", "weight": 1})
call("commit", "commit_sandbox", {"sandbox": s})

section("E5 leaf -> total: P3 gets children, its inputs move to P3a")
s = sb("e5")
call("grow (refused without move_to/clear)", "add_elements", {"sandbox": s, "dimension": "Product", "under": "P3", "elements": ["P3a", "P3b"]}, expect_ok=False)
call("grow", "add_elements", {"sandbox": s, "dimension": "Product", "under": "P3", "elements": ["P3a", "P3b"], "move_to": "P3a"})
call("write P3b", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Product="P3b"), "value": "5"}]})
call("commit", "commit_sandbox", {"sandbox": s})
check("P3a Jan Qty", val("Sales", C(Product="P3a")), 30)
check("P3 Jan Qty (now a total)", val("Sales", C(Product="P3")), 35)
check("P3 Jan Revenue via rule on leaves", val("Sales", C(Product="P3", Measure="Revenue")), 45 + 0)  # P3b has no price

section("E6 total -> leaf: Group A loses its children (moved up to All Products)")
s = sb("e6")
call("move P1 up", "move_element", {"sandbox": s, "dimension": "Product", "element": "P1", "from": "Group A", "to": "All Products"})
call("move P2 up", "move_element", {"sandbox": s, "dimension": "Product", "element": "P2", "from": "Group A", "to": "All Products"})
call("write Group A as a leaf", "write_cells", {"sandbox": s, "cube": "Sales", "cells": [{"cell": C(Product="Group A"), "value": "7"}]})
call("commit", "commit_sandbox", {"sandbox": s})
check("Group A Jan (leaf now)", val("Sales", C(Product="Group A")), 7)
check("All Products Jan", val("Sales", C(Product="All Products")), 10 + 20 + 35 + 7)

section("E7 a leaf becomes a total by moving another element under it (Core takes Group A)")
s = sb("e7")
call("new leaf Core", "add_elements", {"sandbox": s, "dimension": "Product", "under": "All Products", "elements": ["Core"]})
call("move Group A under Core", "move_element", {"sandbox": s, "dimension": "Product", "element": "Group A", "from": "All Products", "to": "Core"})
call("commit", "commit_sandbox", {"sandbox": s})
check("Core Jan = Group A", val("Sales", C(Product="Core")), 7)
s = sb("e7b")
call("Group A (a leaf with data) -> total via move_element of P1 under it: what happens?", "move_element",
     {"sandbox": s, "dimension": "Product", "element": "P1", "from": "All Products", "to": "Group A"}, expect_ok=False)
call("discard", "discard_sandbox", {"sandbox": s})

section("E8 element types: a leaf product -> text; a total -> text; a total -> numeric leaf type")
s = sb("e8")
call("P1 -> text (summed dimension, expect refusal)", "set_metadata", {"sandbox": s, "dimension": "Product", "element": "P1", "type": "text"}, expect_ok=False)
call("All Products -> text (total, expect refusal)", "set_metadata", {"sandbox": s, "dimension": "Product", "element": "All Products", "type": "text"}, expect_ok=False)
call("Revenue (rule target) -> text (expect refusal)", "set_metadata", {"sandbox": s, "dimension": "Measure", "element": "Revenue", "type": "text"}, expect_ok=False)
call("discard", "discard_sandbox", {"sandbox": s})

section("E9 everything above survives a restart")
restart("after element changes")
check("Price", val("Sales", C(Measure="Price")), "1.23")
check("Note P2 (cleared when back to number)", val("Sales", C(Measure="Note", Product="P2")), None)
check("P3 total", val("Sales", C(Product="P3")), 35)
check("Group A leaf", val("Sales", C(Product="Group A")), 7)
check("Core", val("Sales", C(Product="Core")), 7)

# ---------------------------------------------------------------- renames with other sandboxes open
section("R1 sandbox W writes P1 under old names; sandbox R renames P1->Widget and Sales->Orders and commits first")
w = sb("writer")
call("W writes P1 Feb", "write_cells", {"sandbox": w, "cube": "Sales", "cells": [{"cell": C(Month="Feb"), "value": "111"}]})
r = sb("renamer")
call("rename element", "rename", {"sandbox": r, "kind": "element", "dimension": "Product", "from": "P1", "to": "Widget"})
call("rename cube", "rename", {"sandbox": r, "kind": "cube", "from": "Sales", "to": "Orders"})
call("rename dimension", "rename", {"sandbox": r, "kind": "dimension", "from": "Month", "to": "Period"})
call("commit renames", "commit_sandbox", {"sandbox": r})
check("base under new names", val("Orders", {"Version": "Budget", "Product": "Widget", "Period": "Jan", "Measure": "Qty"}), 10)
check("W still reads its write (old names)", val("Sales", C(Month="Feb"), w), 111)
call("W refresh first", "refresh_sandbox", {"sandbox": w})
check("W reads under new names after refresh", val("Orders", {"Version": "Budget", "Product": "Widget", "Period": "Feb", "Measure": "Qty"}, w), 111)
call("W writes more under OLD names", "write_cells", {"sandbox": w, "cube": "Sales", "cells": [{"cell": C(Month="Mar"), "value": "222"}]})
call("W refresh", "refresh_sandbox", {"sandbox": w})
call("W commit", "commit_sandbox", {"sandbox": w})
NEW = {"Version": "Budget", "Product": "Widget", "Measure": "Qty"}
check("base Widget Feb (W's write)", val("Orders", {**NEW, "Period": "Feb"}), 111)
check("base Widget Mar (W's write after rename)", val("Orders", {**NEW, "Period": "Mar"}), 222)

section("R2 rename inside a sandbox, then write and read under the new names in the same sandbox")
s = sb("r2")
call("rename P2 -> Gadget", "rename", {"sandbox": s, "kind": "element", "dimension": "Product", "from": "P2", "to": "Gadget"})
call("write Gadget", "write_cells", {"sandbox": s, "cube": "Orders", "cells": [{"cell": {**NEW, "Product": "Gadget", "Period": "Jan"}, "value": "99"}]})
call("rename attribute-less cube again Orders -> Sales2", "rename", {"sandbox": s, "kind": "cube", "from": "Orders", "to": "Sales2"})
check("Gadget in sandbox", val("Sales2", {**NEW, "Product": "Gadget", "Period": "Jan"}, s), 99)
call("commit", "commit_sandbox", {"sandbox": s})
restart("after renames")
check("Gadget after restart", val("Sales2", {**NEW, "Product": "Gadget", "Period": "Jan"}), 99)
check("Widget Mar after restart", val("Sales2", {**NEW, "Period": "Mar"}), 222)
check("Revenue rule still works (Widget Jan = 10 x 1.23)", val("Sales2", {**NEW, "Period": "Jan", "Measure": "Revenue"}), 12.3)

section("R3 two renames of the same thing in two sandboxes")
a = sb("ra"); b = sb("rb")
call("A renames Gadget -> G1", "rename", {"sandbox": a, "kind": "element", "dimension": "Product", "from": "Gadget", "to": "G1"})
call("B renames Gadget -> G2", "rename", {"sandbox": b, "kind": "element", "dimension": "Product", "from": "Gadget", "to": "G2"})
call("A commit", "commit_sandbox", {"sandbox": a})
call("B commit (expect a clear refusal/conflict)", "commit_sandbox", {"sandbox": b}, expect_ok=False)
call("discard B", "discard_sandbox", {"sandbox": b}, expect_ok=True)

# ---------------------------------------------------------------- delete a cube, rebuild under the same name
CUBE2 = {"name": "Sales2", "description": "rebuilt", "dimensions": ["Version", "Product", "Period", "Measure"]}
G = {"Version": "Budget", "Product": "Widget", "Period": "Jan", "Measure": "Qty"}
section("D1 delete Sales2 (commit), then add a new Sales2 with the same dimensions (commit)")
before = val("Sales2", G)
s = sb("d1")
call("delete", "delete_cube", {"sandbox": s, "cube": "Sales2"})
call("commit", "commit_sandbox", {"sandbox": s})
del_version = None
err, h = S.raw("activity", {"limit": 1})
print("  latest activity:", short(h, 300))
s = sb("d1b")
call("re-add same name", "add_cube", {"sandbox": s, "cube": CUBE2})
check("new cube is empty in the sandbox", val("Sales2", G, s), None)
call("write new cube", "write_cells", {"sandbox": s, "cube": "Sales2", "cells": [{"cell": G, "value": "5"}]})
call("commit", "commit_sandbox", {"sandbox": s})
check("new cube value", val("Sales2", G), 5)
check("old Feb value must not leak into the new cube", val("Sales2", {**G, "Period": "Feb"}), None)
restart("after delete + re-add")
check("new cube after restart", val("Sales2", G), 5)
check("no old values after restart", val("Sales2", {**G, "Period": "Feb"}), None)

section("D2 delete and re-add in ONE sandbox, with different dimensions (drop Version)")
s = sb("d2")
call("delete", "delete_cube", {"sandbox": s, "cube": "Sales2"})
call("re-add without Version", "add_cube", {"sandbox": s, "cube": {"name": "Sales2", "description": "v3", "dimensions": ["Product", "Period", "Measure"]}})
call("write", "write_cells", {"sandbox": s, "cube": "Sales2", "cells": [{"cell": {"Product": "Widget", "Period": "Jan", "Measure": "Qty"}, "value": "8"}]})
check("in sandbox", val("Sales2", {"Product": "Widget", "Period": "Jan", "Measure": "Qty"}, s), 8)
call("commit", "commit_sandbox", {"sandbox": s})
check("base", val("Sales2", {"Product": "Widget", "Period": "Jan", "Measure": "Qty"}), 8)
restart("after delete + re-add in one sandbox")
check("after restart", val("Sales2", {"Product": "Widget", "Period": "Jan", "Measure": "Qty"}), 8)

section("D3 a sandbox opened BEFORE the delete + re-add writes to the old cube, then commits")
o = sb("old-writer")
call("old writer writes", "write_cells", {"sandbox": o, "cube": "Sales2", "cells": [{"cell": {"Product": "Widget", "Period": "Feb", "Measure": "Qty"}, "value": "3"}]})
s = sb("d3")
call("delete", "delete_cube", {"sandbox": s, "cube": "Sales2"})
call("re-add same dims", "add_cube", {"sandbox": s, "cube": {"name": "Sales2", "description": "v4", "dimensions": ["Product", "Period", "Measure"]}})
call("commit", "commit_sandbox", {"sandbox": s})
call("old writer refresh (should say the cube it wrote to is gone, or carry on clearly)", "refresh_sandbox", {"sandbox": o}, expect_ok=False)
call("old writer commit (should be refused: its cube was deleted)", "commit_sandbox", {"sandbox": o}, expect_ok=False)
check("new cube must not get the old writer's value", val("Sales2", {"Product": "Widget", "Period": "Feb", "Measure": "Qty"}), None)

section("D4 revert the delete+re-add commit (revert_version)")
err, act = S.raw("activity", {"limit": 3})
print("  activity:", short(act, 600))

section("D5 delete a dimension and re-add one of the same name with other elements")
s = sb("d5")
call("delete Version (no cube uses it now? Sales2 dropped it)", "delete_dimension", {"sandbox": s, "dimension": "Version"})
call("re-add Version", "add_dimension", {"sandbox": s, "dimension": {"name": "Version", "description": "v2", "hierarchies": {}, "elements": {"Plan": {}, "Forecast": {}}}})
call("commit", "commit_sandbox", {"sandbox": s})
err, d = S.raw("describe_model", {"dimension": "Version"})
print("  Version now:", short(d, 300))
restart("after dimension delete + re-add")
err, d = S.raw("describe_model", {"dimension": "Version"})
print("  Version after restart:", short(d, 300))

S.stop()
print("\n=== SUMMARY:", len(fails), "unexpected")
for f in fails:
    print(" -", f)
