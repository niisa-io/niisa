# SPDX-License-Identifier: AGPL-3.0-only
"""Scale test checks and timings, independent of the engine's own arithmetic.

    python3 check.py RUN_DIR

Starts a server on RUN_DIR/models (timed: the restart), then checks every rule in sales and
finance against values computed here from the generated files, facts.json and the source cubes,
then times reads, a Budget write and commit, and explain. Writes RUN_DIR/check.json.
"""
from __future__ import annotations

import csv, json, random, sys, time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build import Server, Steps, months, ALL_MONTHS, CUR_CC  # noqa: E402

run = Path(sys.argv[1])
facts = json.loads((run / "facts.json").read_text())
S = run / "models" / "niisa-sales" / "import"
F = run / "models" / "niisa-finance" / "import"
results = []


def ok(name, got, want, tol=Decimal("0.01")):
    g = None if got is None else Decimal(str(got))
    w = None if want is None else Decimal(str(want)).quantize(Decimal("0.0001"))
    good = (g is None and w is None) or (g is not None and w is not None and abs(g - w) <= tol)
    results.append({"check": name, "ok": good, "got": str(g), "want": str(w), "tol": str(tol)})
    if not good:
        print(f"  FAIL {name}: got {g}, want {w} (tol {tol})", flush=True)
    return good


step = Steps(run)
t = time.time()
srv = Server(run / "models", run / "server-check.err")
step(srv, "restart: start server on the built models", "describe_model", {})
step.note("restart total", time.time() - t, srv.rss())


def cells(model, cube, cs):
    r = srv.call("read_cells", {"model": model, "cube": cube, "cells": cs})
    fixed = r.get("fixed", {})
    return [c.get("value") for c in r["cells"]]


def one(model, cube, cell):
    return cells(model, cube, [cell])[0]


TOT = {"Customer": "Total Customers", "Product": "Total Products"}
sums = facts["sums"]  # "version|month|cur|cc" -> [qty, gross local, gross AUD]
fx = {}
for r in csv.DictReader(open(F / "fx_rates.csv")):
    fx[(r["Version"], r["Month"], r["Currency"], r["FX Measure"])] = Decimal(r["value"])


def agg(version, m, cur=None, i=0):
    return sum(Decimal(str(v[i])) for k, v in sums.items() if k.split("|")[0] == version and k.split("|")[1] == m and (cur is None or k.split("|")[2] == cur))


rng = random.Random(1)
sample_months = {"Actual": ["Jul-23", "Mar-25", "Nov-26"], "Budget": ["Aug-23", "Jan-27", "Jun-28"], "Forecast": ["Dec-24", "Oct-26", "May-28"]}
pairs_n = facts["pairs"]
leaf_tol = Decimal("0.006") * pairs_n  # one half-cent of rounding per leaf, at most

print("== totals by currency (inputs and BudgetGross)", flush=True)
for v, ms in sample_months.items():
    for m in ms:
        if v == "Actual" and m not in facts["actual_months"]:
            continue
        for cur in ("AUD", "USD", "NZD"):
            q = one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": cur, "Sales Measure": "Qty"})
            g = one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": cur, "Sales Measure": "Gross Sales"})
            if cur == "AUD":  # ToAUD / ToAUDBudget / ToAUDQty: every customer, converted
                ok(f"{v} {m} AUD Qty (ToAUDQty for Budget; AUD inputs)", q, agg(v, m, None, 0) if v == "Budget" else agg(v, m, "AUD", 0), Decimal("0"))
                ok(f"{v} {m} AUD Gross Sales (ToAUD / ToAUDBudget)", g, agg(v, m, None, 2), leaf_tol)
            else:
                ok(f"{v} {m} {cur} Qty", q, agg(v, m, cur, 0), Decimal("0"))
                ok(f"{v} {m} {cur} Gross Sales" + (" (BudgetGross)" if v == "Budget" else ""), g, agg(v, m, cur, 1), leaf_tol)
                asp = one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": cur, "Sales Measure": "ASP"})
                if v in ("Actual", "Budget"):  # ASP (Actual, all) and BudgetASP (totals): Gross / Qty
                    ok(f"{v} {m} {cur} ASP at totals = Gross / Qty", asp, Decimal(g) / Decimal(q), Decimal("0.01"))

print("== hierarchies agree", flush=True)
for v, m in (("Actual", "Mar-25"), ("Budget", "Jan-27")):
    base = one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": "AUD", "Sales Measure": "Qty"})
    for dim, top in (("Customer", "Customers by Channel"), ("Customer", "Customers by Segment"), ("Customer", "Customers by Account Manager"),
                     ("Product", "Products by Pack Format"), ("Product", "Products by Supplier"), ("Product", "Products by Launch Year")):
        ok(f"{v} {m} Qty under {top} = under the main hierarchy", one("niisa-sales", "Monthly Sales", {**TOT, dim: top, "Version": v, "Month": m, "Currency": "AUD", "Sales Measure": "Qty"}), base, Decimal("0"))

print("== leaves: ASP, BudgetGross, ToAUD*, OPEX", flush=True)
want_pairs = None
for v, fy, m in (("Actual", 26, "Mar-26"), ("Budget", 27, "Jan-27"), ("Forecast", 28, "May-28")):
    rows = {}
    with open(S / f"{v}_FY{fy}.csv") as f:
        for r in csv.DictReader(f):
            if r["Month"] == m:
                rows.setdefault((r["Customer"], r["Product"]), {})[r["Sales Measure"]] = (r["Currency"], Decimal(r["value"]))
    keys = sorted(rows)
    picks = rng.sample(keys, min(12, len(keys)))
    for c, p in picks:
        d = rows[(c, p)]
        cur = d["Qty"][0]
        cell = {"Version": v, "Month": m, "Customer": c, "Product": p}
        got = dict(zip(["q", "g", "a", "qa", "ga", "aa"], cells("niisa-sales", "Monthly Sales", [
            {**cell, "Currency": cur, "Sales Measure": "Qty"}, {**cell, "Currency": cur, "Sales Measure": "Gross Sales"}, {**cell, "Currency": cur, "Sales Measure": "ASP"},
            {**cell, "Currency": "AUD", "Sales Measure": "Qty"}, {**cell, "Currency": "AUD", "Sales Measure": "Gross Sales"}, {**cell, "Currency": "AUD", "Sales Measure": "ASP"}])))
        rate = Decimal(1) if cur == "AUD" else fx[(v, m, cur, "Avg Rate")]
        q = d["Qty"][1]
        if v == "Budget":
            a = d["ASP"][1]
            ok(f"leaf {v} {m} {c} {p} BudgetGross = Qty x ASP", got["g"], q * a)
            ok(f"leaf {v} {m} {c} {p} AUD Gross (ToAUDBudget)", got["ga"], q * a * rate)
            if cur != "AUD":
                ok(f"leaf {v} {m} {c} {p} ToAUDQty", got["qa"], q, Decimal(0)); ok(f"leaf {v} {m} {c} {p} ToAUDASP", got["aa"], a, Decimal(0))
        else:
            g = d["Gross Sales"][1]
            ok(f"leaf {v} {m} {c} {p} Gross (input)", got["g"], g, Decimal(0))
            ok(f"leaf {v} {m} {c} {p} AUD Gross (ToAUD)", got["ga"], g * rate)
            if v == "Actual":
                ok(f"leaf {v} {m} {c} {p} ASP = Gross / Qty", got["a"], g / q)
        if v != "Actual" and int(m[-2:]) - (0 if m[:3] in ("Jan", "Feb", "Mar", "Apr", "May", "Jun") else -1) in facts["opex_fys"]:
            tot = one("niisa-sales", "PL OPEX", {"Version": v, "Currency": "AUD", "Month": m})
            gt = one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": "AUD", "Sales Measure": "Gross Sales"})
            o = one("niisa-sales", "Monthly Sales", {**cell, "Currency": "AUD", "Sales Measure": "OPEX"})
            ok(f"leaf {v} {m} {c} {p} OPEX = PL OPEX x share", o, Decimal(tot) * Decimal(got["ga"]) / Decimal(gt))

print("== OPEX totals = the P&L's", flush=True)
for v, ms in (("Actual", ["Jul-23", "Jun-25", "Nov-26"]), ("Budget", ["Jul-26", "Mar-27", "Jun-28"]), ("Forecast", ["Nov-26", "Feb-28"])):
    for m in ms:
        tot = one("niisa-sales", "PL OPEX", {"Version": v, "Currency": "AUD", "Month": m})
        o = one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": "AUD", "Sales Measure": "OPEX"})
        ok(f"{v} {m} OPEX total = P&L M_OPEX", o, tot, Decimal("0") if v == "Actual" else leaf_tol)
for v, m in (("Actual", "Dec-26"), ("Budget", "Jun-26"), ("Forecast", "Jul-23")):
    ok(f"{v} {m} OPEX empty outside its years", one("niisa-sales", "Monthly Sales", {**TOT, "Version": v, "Month": m, "Currency": "AUD", "Sales Measure": "OPEX"}), None)

print("== finance: salesByCC, payroll, FX totals", flush=True)
for m in ("Jul-26", "Jan-27", "Jun-27"):
    for cc, cur in (("CC310", "AUD"), ("CC311", "NZD"), ("CC330", "USD")):
        got = one("niisa-finance", "Profit and Loss", {"Version": "Budget", "Currency": "AUD", "Month": m, "PL Account": "4001", "Cost Centre": cc, "PL Measures": "Amount"})
        ok(f"P&L Budget {m} 4001 {cc} (salesByCC) = AUD Gross Sales of {cur} customers", got, agg("Budget", m, cur, 2), leaf_tol)
for m in ("Jul-26", "Mar-27"):
    for acct in ("6001", "6003"):
        got = one("niisa-finance", "Profit and Loss", {"Version": "Budget", "Currency": "AUD", "Month": m, "PL Account": acct, "Cost Centre": "Total Cost Centres", "PL Measures": "Amount"})
        want = one("niisa-finance", "Payroll", {"Version": "Budget", "Month": m, "PL Account": acct, "Cost Centre": "Total Cost Centres"})
        ok(f"P&L Budget {m} {acct} (payroll) = the HR link", got, want, Decimal("0"))
for v in ("Actual", "Budget", "Forecast"):
    for fy in (24, 27):
        for cur in ("USD", "NZD"):
            avg = one("niisa-finance", "FX Cross Rates", {"Version": v, "Month": f"FY{fy}", "Currency": cur, "FX Measure": "Avg Rate"})
            ok(f"FX {v} FY{fy} {cur} Avg Rate total = average of months", avg, sum(fx[(v, m, cur, "Avg Rate")] for m in months(fy)) / 12, Decimal("0.0001"))
            cl = one("niisa-finance", "FX Cross Rates", {"Version": v, "Month": f"FY{fy}", "Currency": cur, "FX Measure": "Closing Rate"})
            ok(f"FX {v} FY{fy} {cur} Closing Rate total = last month", cl, fx[(v, months(fy)[-1], cur, "Closing Rate")], Decimal("0.0001"))

print("== timings", flush=True)
step(srv, "read: top total, OPEX, Budget FY27 AUD", "read_cells", {"model": "niisa-sales", "cube": "Monthly Sales", "cells": [{**TOT, "Version": "Budget", "Month": "FY27", "Currency": "AUD", "Sales Measure": "OPEX"}]})
step(srv, "read_slice: channels x FY27 months, Budget Gross", "read_slice", {"model": "niisa-sales", "cube": "Monthly Sales",
     "rows": {"dimension": "Customer", "parent": "Customers by Channel"}, "columns": {"dimension": "Month", "parent": "FY27", "leaves": True},
     "filter": {"Version": "Budget", "Currency": "AUD", "Sales Measure": "Gross Sales", "Product": "Total Products"}})
step(srv, "read_slice: suppliers x versions, FY27 Gross", "read_slice", {"model": "niisa-sales", "cube": "Monthly Sales",
     "rows": {"dimension": "Product", "parent": "Products by Supplier"}, "columns": {"dimension": "Version", "leaves": True},
     "filter": {"Month": "FY27", "Currency": "AUD", "Sales Measure": "Gross Sales", "Customer": "Total Customers"}, "limit": 100})
sb = step(srv, "write: sandbox", "create_sandbox", {"model": "niisa-sales", "name": "budget-write"})["sandbox"]
step(srv, "write: Budget USD Qty x1.05 on a brand, Jan-27", "write_cells", {"model": "niisa-sales", "sandbox": sb, "cube": "Monthly Sales", "mode": "scale",
     "spread": "proportional", "cells": [{"cell": {"Version": "Budget", "Month": "Jan-27", "Currency": "USD", "Sales Measure": "Qty", "Customer": "Total Customers", "Product": "Harvest Farm"}, "value": "1.05"}]})
step(srv, "write: read OPEX total in sandbox", "read_cells", {"model": "niisa-sales", "sandbox": sb, "cube": "Monthly Sales", "cells": [{**TOT, "Version": "Budget", "Month": "Jan-27", "Currency": "AUD", "Sales Measure": "OPEX"}]})
c = step(srv, "write: commit", "commit_sandbox", {"model": "niisa-sales", "sandbox": sb})
rb = step(srv, "revert: sandbox", "create_sandbox", {"model": "niisa-sales", "name": "undo-write", "revert_version": c["version"]})["sandbox"]
step(srv, "revert: commit (the run's data as built again)", "commit_sandbox", {"model": "niisa-sales", "sandbox": rb})
step(srv, "explain an OPEX leaf", "explain_cell", {"model": "niisa-sales", "cube": "Monthly Sales", "cell": {"Version": "Budget", "Month": "Jan-27", "Currency": "AUD", "Sales Measure": "OPEX", "Customer": "Total Customers", "Product": "Total Products"}}, ok_error=True)
t = time.time()
info = srv.call("describe_model", {"model": "niisa-sales", "dimension": "Product"})
srv.stop()
step.note("stop", time.time() - t)
bad = [r for r in results if not r["ok"]]
(run / "check.json").write_text(json.dumps({"checks": len(results), "failed": len(bad), "results": results}, indent=1))
print(f"checks: {len(results)}, failed: {len(bad)}", flush=True)
