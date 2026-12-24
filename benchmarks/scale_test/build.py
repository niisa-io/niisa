# SPDX-License-Identifier: AGPL-3.0-only
"""Scale test build (roadmap: Scale test). Runs on the cloud server.

    python3 build.py RUN_DIR --customers 20000 --products 250000 [--src ~/scale/models] [--stop-after STEP]

Copies niisa-sales, niisa-finance and niisa-hr from --src into RUN_DIR/models (the copies there
are never touched again), grows them through one server (--models, stdio), and writes
RUN_DIR/steps.jsonl (one line per step: seconds, server RSS) and RUN_DIR/facts.json (what the
checks need). Deterministic for a given seed.
"""
from __future__ import annotations

import argparse, bisect, csv, json, math, multiprocessing as mp, os, random, shutil, subprocess, sys, time
from pathlib import Path

# NIISA_BIN chooses the binary (Nov 28: it was ignored, so two full-size runs measured the same
# Nov 27 build); the run records which binary it used.
BIN = os.environ.get("NIISA_BIN") or os.path.expanduser("~/scale/src/engine/target/release/niisa")
FYS = [24, 25, 26, 27, 28]
MON = ["Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar", "Apr", "May", "Jun"]
ACTUAL_TO = "Nov-26"          # Actuals: history and the current year to date
OPEX_FYS = [27, 28]           # the OPEX rule: current and future years
CUR_CC = {"AUD": "CC310", "NZD": "CC311", "USD": "CC330"}
CHANNELS = ["Retail", "Wholesale", "Foodservice", "Online", "Export"]
SEGMENTS = ["Key Account", "Large", "Medium", "Small"]
PACKS = ["Bottle", "Carton", "Bag", "Box", "Tin", "Jar", "Pouch"]


def months(fy):  # Jul-(fy-1) .. Jun-fy
    return [f"{m}-{fy - 1 if i < 6 else fy:02d}" for i, m in enumerate(MON)]


ALL_MONTHS = [m for fy in FYS for m in months(fy)]
ACTUAL_MONTHS = ALL_MONTHS[: ALL_MONTHS.index(ACTUAL_TO) + 1]


class Server:
    def __init__(self, folder: Path, log: Path):
        self.t0 = time.time()
        self.p = subprocess.Popen([BIN, "serve", str(folder), "--models"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=open(log, "a"), text=True)
        self.i = 0

    def rss(self):
        try:
            return int(open(f"/proc/{self.p.pid}/status").read().split("VmRSS:")[1].split()[0]) // 1024
        except Exception:
            return 0

    def call(self, tool, args, ok_error=False):
        self.i += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError(f"server exited during {tool}")
        r = json.loads(line)
        res = r.get("result", {})
        text = "\n".join(c.get("text", "") for c in res.get("content", []))
        err = "error" in r or res.get("isError")
        if err and not ok_error:
            raise RuntimeError(f"{tool} failed: {text or r.get('error')}"[:3000])
        try:
            return json.loads(text)
        except Exception:
            return {"text": text, "error": bool(err)}

    def stop(self):
        self.p.stdin.close()
        self.p.wait(timeout=600)


class Steps:
    def __init__(self, run: Path):
        self.f = open(run / "steps.jsonl", "a")

    def __call__(self, srv, label, tool, args, **kw):
        t = time.time()
        out = srv.call(tool, args, **kw)
        row = {"step": label, "seconds": round(time.time() - t, 3), "rss_mb": srv.rss(), "at": time.strftime("%H:%M:%S")}
        self.f.write(json.dumps(row) + "\n"); self.f.flush()
        print(f"{row['at']} {label:55} {row['seconds']:9.2f}s {row['rss_mb']:7} MB", flush=True)
        return out

    def note(self, label, seconds, rss=0, **extra):
        row = {"step": label, "seconds": round(seconds, 3), "rss_mb": rss, **extra}
        self.f.write(json.dumps(row) + "\n"); self.f.flush()
        print(f"{time.strftime('%H:%M:%S')} {label:55} {seconds:9.2f}s {rss:7} MB {extra if extra else ''}", flush=True)


def read_csv(p):
    with open(p, newline="") as f:
        return list(csv.DictReader(f))


def write_csv(p, header, rows):
    with open(p, "w", newline="") as f:
        w = csv.writer(f); w.writerow(header); w.writerows(rows)


def month_rows():
    """FY24 as a new hierarchy, shaped like the FY25 Calendar (FY > H > Q > month), with its attributes."""
    rows = [["FY24", "", "", "total", "", "", ""]]
    for h in (1, 2):
        rows.append([f"H{h} FY24", "FY24", 1, "total", "", "", ""])
    for q in range(1, 5):
        rows.append([f"Q{q} FY24", f"H{1 if q <= 2 else 2} FY24", 1, "total", "", "", ""])
    ms = months(24)
    for i, m in enumerate(ms):
        prev = ALL_MONTHS[ALL_MONTHS.index(m) - 1] if i else "Jun-23"
        rows.append([m, f"Q{i // 3 + 1} FY24", 1, "numeric", prev, ALL_MONTHS[ALL_MONTHS.index(m) + 1], i + 1])
    return ["element", "parent", "weight", "type", "Previous Month", "Next Month", "Month Value"], rows


def fx_rates(seed):
    """Avg and Closing rates (AUD per unit) for every version and month: a random walk per currency,
    Budget flat within a year."""
    rng = random.Random(seed)
    out = {}
    for cur, base in (("USD", 1.50), ("NZD", 0.92)):
        x = base
        walk = {}
        for m in ALL_MONTHS:
            x *= math.exp(rng.gauss(0, 0.012)); walk[m] = x
        for v in ("Actual", "Forecast", "Budget"):
            for fy in FYS:
                for m in months(fy):
                    if v == "Budget":
                        avg = walk[months(fy)[0]] * 1.01
                    elif v == "Forecast":
                        avg = walk[m] * (1 + rng.gauss(0, 0.004))
                    else:
                        avg = walk[m]
                    out[(v, m, cur, "Avg Rate")] = round(avg, 6)
                    out[(v, m, cur, "Closing Rate")] = round(avg * (1 + rng.gauss(0, 0.003)), 6)
    return out


# ---------- data generation (worker processes) ----------
G = {}


def init_worker(state):
    G.update(state)


def season(m):
    return 1 + 0.15 * math.sin(2 * math.pi * ALL_MONTHS.index(m) / 12)


def gen_file(job):
    """One version and one financial year: rows in the customer's currency. Actual also returns
    (and writes) the hard-coded OPEX for its months up to ACTUAL_TO."""
    version, fy, path = job
    pairs, base, price, ccur, fx, opex = G["pairs"], G["base"], G["price"], G["ccur"], G["fx"], G["opex"]
    rng = random.Random(f"{G['seed']}-{version}-{fy}")
    n = 0
    sums = {}
    with open(path, "w") as f:
        f.write("Version,Currency,Month,Customer,Product,Sales Measure,value\n")
        for m in months(fy):
            if version == "Actual" and m not in ACTUAL_MONTHS:
                continue
            s = season(m) * (1 + 0.04 * (FYS.index(fy)))
            gs_aud = []
            lines = []
            for k, (c, p) in enumerate(pairs):
                cur = ccur[c]
                rate = 1.0 if cur == "AUD" else fx[(version, m, cur, "Avg Rate")]
                if version == "Budget":
                    q = max(1, round(base[k] * s * 1.05 * rng.uniform(0.9, 1.1)))
                    asp = round(price[p] * 1.03 / rate, 2)
                    lines.append(f"Budget,{cur},{m},{c},{p},Qty,{q}\nBudget,{cur},{m},{c},{p},ASP,{asp:.2f}\n")
                    g = round(q * asp, 2)  # BudgetGross: Qty * ASP
                else:
                    q = max(1, round(base[k] * s * rng.uniform(0.8, 1.2)))
                    g = round(q * price[p] / rate * rng.uniform(0.97, 1.03), 2)
                    lines.append(f"{version},{cur},{m},{c},{p},Qty,{q}\n{version},{cur},{m},{c},{p},Gross Sales,{g:.2f}\n")
                gs_aud.append(g * rate)
                key = (version, m, cur, CUR_CC[cur])
                a = sums.setdefault(key, [0, 0.0, 0.0])
                a[0] += q; a[1] += g; a[2] += g * rate
                n += 2
            f.write("".join(lines))
            if version == "Actual":  # hard-coded OPEX: P&L OPEX (AUD) by AUD Gross Sales share, rounding fixed to the cent
                total = opex[m]
                tg = sum(gs_aud)
                cents = round(total * 100)
                raw = [x / tg * cents for x in gs_aud]
                fl = [math.floor(x) for x in raw]
                left = cents - sum(fl)
                for k in sorted(range(len(raw)), key=lambda k: fl[k] - raw[k])[:left]:
                    fl[k] += 1
                f.write("".join(f"Actual,AUD,{m},{c},{p},OPEX,{v / 100:.2f}\n" for (c, p), v in zip(pairs, fl) if v))
                n += sum(1 for v in fl if v)
    return path, n, {"|".join(k): v for k, v in sums.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("--customers", type=int, default=20000)
    ap.add_argument("--products", type=int, default=250000)
    ap.add_argument("--per-customer", type=int, default=12)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--src", type=Path, default=Path("~/scale/models").expanduser())
    ap.add_argument("--stop-after", default="")
    a = ap.parse_args()
    run = a.run
    if run.exists():
        sys.exit(f"{run} exists: use a new run folder")
    folder = run / "models"
    folder.mkdir(parents=True)
    for m in ("niisa-sales", "niisa-finance", "niisa-hr"):
        shutil.copytree(a.src / m, folder / m, ignore=shutil.ignore_patterns("*.sock", "*.lock", "._*", "niisa.pid"))
    S, F = folder / "niisa-sales" / "import", folder / "niisa-finance" / "import"
    S.mkdir(exist_ok=True); F.mkdir(exist_ok=True)
    rng = random.Random(a.seed)
    step = Steps(run)
    facts = {"customers": a.customers, "products": a.products, "per_customer": a.per_customer, "seed": a.seed,
             "actual_months": ACTUAL_MONTHS, "opex_fys": OPEX_FYS}

    t = time.time()
    srv = Server(folder, run / "server.err")
    step(srv, "start server (3 models)", "describe_model", {})
    step.note("server ready", time.time() - t, srv.rss())
    step.note(f"binary {BIN}, built {time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(BIN)))}", 0, 0)

    # ---------- finance: FY24, FX rates, P&L FY24 ----------
    mh, mr = month_rows()
    write_csv(F / "month_fy24.csv", mh, mr); write_csv(S / "month_fy24.csv", mh, mr)
    fx = fx_rates(a.seed)
    write_csv(F / "fx_rates.csv", ["Version", "Month", "Currency", "FX Measure", "value"], [[*k, f"{v:.6f}"] for k, v in fx.items()])
    sb = step(srv, "finance: sandbox", "create_sandbox", {"model": "niisa-finance", "name": "scale-structure"})["sandbox"]
    step(srv, "finance: Month FY24", "load_dimension", {"model": "niisa-finance", "sandbox": sb, "dimension": "Month", "file": "month_fy24.csv"})
    step(srv, "finance: commit", "commit_sandbox", {"model": "niisa-finance", "sandbox": sb})
    step(srv, "finance: FX rates (5 yrs x 3 versions)", "load_data", {"model": "niisa-finance", "cube": "FX Cross Rates", "file": "fx_rates.csv", "round": True})
    step(srv, "finance: P&L FY24 = FY25 x 0.95", "copy_slice", {"model": "niisa-finance", "cube": "Profit and Loss", "source": {"Month": "FY25"}, "target": {"Month": "FY24"}, "factor": "0.95"})
    if a.stop_after == "finance":
        srv.stop(); return

    # ---------- sales structure ----------
    old_c = read_csv(a.src / "niisa-sales/import/a_cust.csv")
    attrs = {}
    for r in old_c:
        attrs.setdefault(r["Customer"], {})[r["#_Customer_"]] = r["value"]
    parent_c = {r["element"]: r["parent"] for r in read_csv(a.src / "niisa-sales/import/d_cust.csv") if r["type"] == "numeric"}
    old_ids = sorted(parent_c)
    by_cur = {}
    for c in old_ids:
        by_cur.setdefault(attrs[c]["Currency"], []).append(c)
    cust = list(old_ids)
    cols = ["Name", "City", "Country", "Region", "Currency", "State", "Code : Name", "Cost Centre"]
    new_attrs = ["Channel", "Segment", "Account Manager"]
    crow = []
    nam = len(cust)
    for i in range(len(old_ids) + 1, a.customers + 1):
        cur = rng.choices(["AUD", "NZD", "USD"], [70, 15, 15])[0]
        tmpl = rng.choice(by_cur[cur])
        cid = f"CUST-{i:05d}"
        at = dict(attrs[tmpl]); at["Name"] = f"{attrs[tmpl]['Name']} {i}"; at["Code : Name"] = f"{cid} : {at['Name']}"
        attrs[cid] = at; parent_c[cid] = parent_c[tmpl]; cust.append(cid)
    ams = [f"AM {k:02d}" for k in range(1, 41)]
    for c in cust:
        at = attrs[c]
        at["Channel"] = rng.choice(CHANNELS); at["Segment"] = rng.choices(SEGMENTS, [5, 15, 30, 50])[0]; at["Account Manager"] = rng.choice(ams)
    head = ["element", "parent"] + cols + new_attrs
    for h, vals, pre, key in (("Customers by Channel", CHANNELS, "Channel: ", "Channel"), ("Customers by Segment", SEGMENTS, "Segment: ", "Segment"),
                              ("Customers by Account Manager", ams, "AM: ", "Account Manager")):
        crow.append([h, ""] + [""] * (len(cols) + 3))
        crow += [[pre + v, h] + [""] * (len(cols) + 3) for v in vals]
    for c in cust:
        at = attrs[c]
        crow.append([c, parent_c[c]] + [at.get(k, "") for k in cols] + [at[k] for k in new_attrs])
        crow.append([c, "Channel: " + at["Channel"]] + [""] * (len(cols) + 3))
        crow.append([c, "Segment: " + at["Segment"]] + [""] * (len(cols) + 3))
        crow.append([c, "AM: " + at["Account Manager"]] + [""] * (len(cols) + 3))
    write_csv(S / "customers.csv", head, crow)

    pa = {}
    for r in read_csv(a.src / "niisa-sales/import/a_prod.csv"):
        pa.setdefault(r["Product"], {})[r["#_Product_"]] = r["value"]
    parent_p = {r["element"]: r["parent"] for r in read_csv(a.src / "niisa-sales/import/d_prod.csv") if r["type"] == "numeric"}
    prods = sorted(parent_p)
    old_p = list(prods)
    for i in range(len(old_p) + 1, a.products + 1):
        tmpl = rng.choice(old_p)
        pid = f"PRD-{i:06d}"
        at = dict(pa[tmpl]); at["Name"] = f"{pa[tmpl]['Name']} {i}"; at["Code : Name"] = f"{pid} : {at['Name']}"
        pa[pid] = at; parent_p[pid] = parent_p[tmpl]; prods.append(pid)
    sups = [f"Supplier {k:02d}" for k in range(1, 61)]
    years = [str(y) for y in range(2015, 2027)]
    for p in prods:
        pa[p]["Pack Format"] = rng.choice(PACKS); pa[p]["Supplier"] = rng.choice(sups); pa[p]["Launch Year"] = rng.choice(years)
    pcols = ["Name", "Code : Name", "UoM", "Pack Size"]; pnew = ["Pack Format", "Supplier", "Launch Year"]
    blank = [""] * (len(pcols) + 3)
    prow = []
    for h, vals, pre in (("Products by Pack Format", PACKS, "Pack: "), ("Products by Supplier", sups, "Supplier: "), ("Products by Launch Year", years, "Launch: ")):
        prow.append([h, ""] + blank); prow += [[pre + v, h] + blank for v in vals]
    for p in prods:
        at = pa[p]
        prow.append([p, parent_p[p]] + [at.get(k, "") for k in pcols] + [at[k] for k in pnew])
        prow.append([p, "Pack: " + at["Pack Format"]] + blank)
        prow.append([p, "Supplier: " + at["Supplier"]] + blank)
        prow.append([p, "Launch: " + at["Launch Year"]] + blank)
    write_csv(S / "products.csv", ["element", "parent"] + pcols + pnew, prow)

    sb = step(srv, "sales: sandbox", "create_sandbox", {"model": "niisa-sales", "name": "scale-structure"})["sandbox"]
    step(srv, "sales: Month FY24", "load_dimension", {"model": "niisa-sales", "sandbox": sb, "dimension": "Month", "file": "month_fy24.csv"})
    for k in new_attrs:
        step(srv, f"sales: attribute Customer.{k}", "add_attribute", {"model": "niisa-sales", "sandbox": sb, "dimension": "Customer", "name": k, "kind": "text"}, ok_error=True)
    r = step(srv, f"sales: customers to {a.customers} + 3 hierarchies", "load_dimension", {"model": "niisa-sales", "sandbox": sb, "dimension": "Customer", "file": "customers.csv", "move": True})
    facts["customer_load"] = {k: v for k, v in r.items() if k != "context"} if isinstance(r, dict) else r
    for k in pnew:
        step(srv, f"sales: attribute Product.{k}", "add_attribute", {"model": "niisa-sales", "sandbox": sb, "dimension": "Product", "name": k, "kind": "text"}, ok_error=True)
    r = step(srv, f"sales: products to {a.products} + 3 hierarchies", "load_dimension", {"model": "niisa-sales", "sandbox": sb, "dimension": "Product", "file": "products.csv", "move": True})
    facts["product_load"] = {k: v for k, v in r.items() if k != "context"} if isinstance(r, dict) else r
    step(srv, "sales: measure OPEX", "add_elements", {"model": "niisa-sales", "sandbox": sb, "dimension": "Sales Measure", "elements": ["OPEX"]})
    step(srv, "sales: link PL OPEX", "save_link", {"model": "niisa-sales", "sandbox": sb, "link": {
        "name": "PL OPEX", "model": "niisa-finance", "cube": "Profit and Loss", "pins": {"PL Account": "M_OPEX", "PL Measures": "Amount"},
        "map": {"Version": "Version", "Currency": "Currency", "Month": "Month"}, "description": "P&L OPEX, all cost centres (scale test)"}})
    step(srv, "sales: commit structure", "commit_sandbox", {"model": "niisa-sales", "sandbox": sb})
    if a.stop_after == "structure":
        srv.stop(); return

    # ---------- data ----------
    opex = {}
    r = srv.call("read_cells", {"model": "niisa-sales", "cube": "PL OPEX",
                                "cells": [{"Version": "Actual", "Currency": "AUD", "Month": m} for m in ACTUAL_MONTHS]})
    facts["pl_opex_read"] = json.dumps(r)[:600]
    cells = r.get("cells") or r.get("values") or []
    for m, cell in zip(ACTUAL_MONTHS, cells):
        v = cell.get("value") if isinstance(cell, dict) else cell
        opex[m] = float(v or 0)
    facts["pl_opex_actual"] = opex
    if not any(opex.values()):
        raise RuntimeError(f"PL OPEX link reads empty: {json.dumps(r)[:800]}")

    old_pairs = {}
    for row in read_csv(a.src / "niisa-sales/import/ms_inputs.csv"):
        if row["Version"] == "Actual":
            old_pairs.setdefault(row["Customer"], set()).add(row["Product"])
    order = list(prods); rng.shuffle(order)
    cum, s = [], 0.0
    for i in range(len(order)):
        s += 1 / (i + 50) ** 0.9; cum.append(s)
    pairs = []
    for c in cust:
        chosen = set(p for p in old_pairs.get(c, ()) if p in parent_p)
        while len(chosen) < a.per_customer:
            chosen.add(order[bisect.bisect(cum, rng.random() * s)])
        pairs += [(c, p) for p in sorted(chosen)]
    base = [max(1.0, rng.lognormvariate(2.3, 0.6)) for _ in pairs]
    price = {p: round(rng.lognormvariate(1.8, 0.7), 2) + 0.5 for p in prods}
    ccur = {c: attrs[c]["Currency"] for c in cust}
    facts["pairs"] = len(pairs)
    facts["distinct_products_sold"] = len({p for _, p in pairs})
    dd = run / "data"; dd.mkdir()
    jobs = [(v, fy, str(dd / f"{v}_FY{fy}.csv")) for v in ("Actual", "Budget", "Forecast") for fy in FYS
            if not (v == "Actual" and months(fy)[0] not in ACTUAL_MONTHS)]
    t = time.time()
    with mp.Pool(min(len(jobs), 10), initializer=init_worker,
                 initargs=({"pairs": pairs, "base": base, "price": price, "ccur": ccur, "fx": fx, "opex": opex, "seed": a.seed},)) as pool:
        res = pool.map(gen_file, jobs)
    rows = sum(n for _, n, _ in res)
    facts["sums"] = {}
    for _, _, sm in res:
        facts["sums"].update(sm)
    step.note(f"generate {len(jobs)} files, {rows:,} rows", time.time() - t, 0, rows=rows,
              bytes=sum(os.path.getsize(p) for p, _, _ in res))
    for p, _, _ in res:
        dst = S / Path(p).name
        os.replace(p, dst)
    (run / "facts.json").write_text(json.dumps(facts))
    if a.stop_after == "generate":
        srv.stop(); return

    first = {}
    for v, fy, p in jobs:
        args = {"model": "niisa-sales", "cube": "Monthly Sales", "file": Path(p).name}
        if v not in first:  # each version's old inputs go with its first load
            first[v] = 1; args["clear"] = {"Version": v}
        step(srv, f"load {v} FY{fy}", "load_data", args)

    sb = step(srv, "sales: sandbox for OPEX rule", "create_sandbox", {"model": "niisa-sales", "name": "opex-rule"})["sandbox"]
    rule = ("rule OpexAlloc for leaves: [Version:{Budget, Forecast}, Month:{" + ", ".join(f"FY{y}" for y in OPEX_FYS) +
            "}, Currency:AUD, Sales Measure:OPEX] = PL OPEX![] * [Sales Measure:Gross Sales] / "
            "[Sales Measure:Gross Sales, Customer:Total Customers, Product:Total Products]")
    facts["opex_rule"] = rule
    step(srv, "save OPEX allocation rule", "save_rule", {"model": "niisa-sales", "sandbox": sb, "cube": "Monthly Sales",
                                                         "rule": {"rule": rule, "description": "Scale test: P&L OPEX by Gross Sales share"}})
    step(srv, "commit OPEX rule", "commit_sandbox", {"model": "niisa-sales", "sandbox": sb})
    (run / "facts.json").write_text(json.dumps(facts))
    t = time.time()
    srv.stop()
    step.note("stop server (checkpoint)", time.time() - t)
    print("built", run, flush=True)


if __name__ == "__main__":
    main()
