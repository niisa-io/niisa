# SPDX-License-Identifier: Apache-2.0
"""Hockey Stick Outfitters: the sample company's dimensions and input data (docs/sample-company.md).

    python3 examples/hockey-stick/generate.py OUT_DIR [--summary]

Writes, for an agent to load through MCP:
  dimensions/<Dimension>.csv   load_dimension tables: element, parent, weight, then attributes
  attributes.json              each dimension's attributes and their kinds (alias, text, numeric, date)
  data/Sales.csv               Units and Price (local currency) by entity, product, channel, month, version
  data/PnL.csv                 operating expenses, depreciation and interest, in each entity's own currency
  data/FX.csv                  Average Rate and Closing Rate to AUD, every version
--summary prints Budget against Actual for the closed months, and the Budget's two halves.

Seeded: the same files every time. Standard library only.
"""

from __future__ import annotations

import csv
import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

SEED = 20261209

# ---------------------------------------------------------------- dimensions

ENTITIES = [
    # name, code, short, currency, country, iso, hemisphere, tax rate, opened, size
    ("Hockey Stick AU", "HS-AU", "AU", "AUD", "Australia", "AU", "South", 0.30, "2016-07-01", 1.00),
    ("Hockey Stick UK", "HS-UK", "UK", "GBP", "United Kingdom", "GB", "North", 0.25, "2019-03-01", 0.35),
    ("Hockey Stick US", "HS-US", "US", "USD", "United States", "US", "North", 0.21, "2021-09-01", 0.55),
]

CATEGORIES = [("Tents", "CAT-T"), ("Packs", "CAT-P"), ("Apparel", "CAT-A")]
PRODUCTS = [
    # name, code, short, category, unit cost AUD, list price AUD, launch month, status, base units, description
    ("Stretch Target 2P", "T-ST2P", "ST 2P", "Tents", 120.0, 349.0, "", "Core", 220,
     "Sleeps two, if the two are very optimistic."),
    ("Hockey Stick Dome", "T-HSD", "HS Dome", "Tents", 210.0, 599.0, "Feb-27", "New", 0,
     "Flat for months, then it goes straight up. In the plan."),
    ("Base Case Bivvy", "T-BCB", "BC Bivvy", "Tents", 60.0, 179.0, "", "Core", 300,
     "Nothing fancy. Usually right."),
    ("Blue Sky Pavilion", "T-BSP", "BS Pav", "Tents", 380.0, 1099.0, "Sep-26", "New", 0,
     "Room for every idea nobody has costed."),
    ("Run Rate 30L", "P-RR30", "RR 30L", "Packs", 45.0, 149.0, "", "Core", 520,
     "Take one good month, carry it all year."),
    ("Sandbagger 65L", "P-SB65", "SB 65L", "Packs", 85.0, 289.0, "", "Core", 260,
     "Holds more than it admits."),
    ("Rounding Error Daypack", "P-RED", "RE Day", "Packs", 22.0, 79.0, "", "Core", 700,
     "Small enough that nobody asks about it."),
    ("Carry Forward Duffel", "P-CFD", "CF Duffel", "Packs", 55.0, 169.0, "", "Discontinued", 240,
     "Last year's, again. Leaving the range in December."),
    ("Variance Poncho", "A-VP", "Var Poncho", "Apparel", 18.0, 69.0, "", "Core", 650,
     "Covers the gap between plan and reality. Mostly."),
    ("Headwind Shell", "A-HWS", "HW Shell", "Apparel", 95.0, 329.0, "", "Core", 380,
     "For the conditions nobody put in the budget."),
    ("Tailwind Fleece", "A-TWF", "TW Fleece", "Apparel", 40.0, 139.0, "", "Core", 480,
     "Makes you feel faster than you are."),
    ("Plug Number Beanie", "A-PNB", "PN Beanie", "Apparel", 8.0, 39.0, "Mar-27", "New", 0,
     "Fills the gap at the top. Nobody checks underneath."),
]

CHANNELS = [
    # name, code, short, price factor, payment terms, share of units
    ("Retail", "CH-RET", "Retail", 1.0000, 0, 0.45),
    ("Online", "CH-ONL", "Online", 0.9500, 0, 0.35),
    ("Wholesale", "CH-WHS", "Whsl", 0.6000, 60, 0.20),
]

ACCOUNTS = [
    # name, code, short, parent, weight, type, source, sign, favourable when
    ("Net Profit", "NP", "Net Profit", "", 1, "Total", "Total", 1, "Higher"),
    ("EBIT", "EBIT", "EBIT", "Net Profit", 1, "Total", "Total", 1, "Higher"),
    ("Interest", "8100", "Interest", "Net Profit", -1, "Below the line", "Input", -1, "Lower"),
    ("Tax", "8900", "Tax", "Net Profit", -1, "Below the line", "Rule", -1, "Lower"),
    ("EBITDA", "EBITDA", "EBITDA", "EBIT", 1, "Total", "Total", 1, "Higher"),
    ("Depreciation", "7100", "Deprec", "EBIT", -1, "Expense", "Input", -1, "Lower"),
    ("Gross Margin", "GM", "GM", "EBITDA", 1, "Total", "Total", 1, "Higher"),
    ("Operating Expenses", "OPEX", "Opex", "EBITDA", -1, "Total", "Total", -1, "Lower"),
    ("Revenue", "4000", "Revenue", "Gross Margin", 1, "Revenue", "Sales", 1, "Higher"),
    ("COGS", "5000", "COGS", "Gross Margin", -1, "Cost of Sales", "Sales", -1, "Lower"),
    ("Salaries", "6100", "Salaries", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
    ("Marketing", "6200", "Marketing", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
    ("Rent", "6300", "Rent", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
    ("Freight", "6400", "Freight", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
    ("IT", "6500", "IT", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
    ("Travel", "6600", "Travel", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
    ("Other Opex", "6900", "Other", "Operating Expenses", 1, "Expense", "Input", -1, "Lower"),
]

# Monthly opex for Hockey Stick AU in FY26 (AUD); other entities scale by size, in local currency.
OPEX_BASE = {"Salaries": 185_000, "Marketing": 50_000, "Rent": 33_000, "Freight": 0, "IT": 13_000,
             "Travel": 6_500, "Other Opex": 8_500, "Depreciation": 11_000, "Interest": 6_000}
FREIGHT_SHARE = 0.045  # of revenue

VERSIONS = [("Actual", "ACT", "Act", "Actual", "Actual", ""),
            ("Budget", "BUD", "Bud", "Plan", "Budget", "Actual"),
            ("Forecast", "FCST", "Fcst", "Plan", "Forecast", "Budget")]

CURRENCIES = [("AUD", "AUD", "AUD", "Australian Dollar", "A$", 36),
              ("GBP", "GBP", "GBP", "Pound Sterling", "£", 826),
              ("USD", "USD", "USD", "US Dollar", "US$", 840)]

SALES_MEASURES = [("Units", "QTY", "Units", "units", 1), ("Price", "PRC", "Price", "local currency", 1),
                  ("Revenue", "REV", "Revenue", "local currency", 0), ("COGS", "CST", "COGS", "local currency", 0),
                  ("Gross Margin", "GM", "GM", "local currency", 0)]
FX_MEASURES = [("Average Rate", "AVG", "Avg", "AUD per unit", 1), ("Closing Rate", "CLS", "Close", "AUD per unit", 1)]

CLOSED_THROUGH = "Nov-26"
FY = {"FY26": 2025, "FY27": 2026}  # the calendar year each starts in (July)


def months():
    """Every month, in order: (name, start date, fiscal year, fiscal month 1..12)."""
    out = []
    for fy, y in FY.items():
        for i in range(12):
            m = (6 + i) % 12 + 1
            yr = y if m >= 7 else y + 1
            out.append((date(yr, m, 1).strftime("%b-%y"), date(yr, m, 1), fy, i + 1))
    return out


MONTHS = months()
MONTH_NAMES = [m[0] for m in MONTHS]


def month_end(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


# ---------------------------------------------------------------- writing

def write_csv(path: Path, header: list[str], rows: list[list]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    return len(rows)


def num(x: float, places: int = 2) -> str:
    return f"{x:.{places}f}"


def dimensions(out: Path) -> dict:
    kinds: dict[str, dict[str, str]] = {}

    def dim(name: str, attrs: dict[str, str], rows: list[list]):
        kinds[name] = {"Code": "alias", "Short Name": "text", **attrs}
        write_csv(out / "dimensions" / f"{name}.csv", ["element", "parent", "weight", "Code", "Short Name", *attrs], rows)

    dim("Entity", {"Currency": "text", "Country": "text", "Country Code": "text", "Hemisphere": "text",
                   "Tax Rate": "numeric fixed(4)", "Opened": "date"},
        [["Group", "", "", "GRP", "Group", "AUD", "", "", "", "", ""]]
        + [[n, "Group", 1, c, s, cur, cty, iso, h, num(t, 4), o] for n, c, s, cur, cty, iso, h, t, o, _ in ENTITIES])

    rows = [["All Products", "", "", "PRD", "All", "", "", "", "", "", ""]]
    rows += [[cat, "All Products", 1, code, cat, "", "", "", "", "", ""] for cat, code in CATEGORIES]
    rows += [[n, cat, 1, c, s, cat, num(cost), num(price), launch, status, desc]
             for n, c, s, cat, cost, price, launch, status, _, desc in PRODUCTS]
    dim("Product", {"Category": "text", "Unit Cost": "numeric fixed(2)", "List Price": "numeric fixed(2)",
                    "Launch Month": "text", "Status": "text", "Description": "text"}, rows)

    dim("Channel", {"Price Factor": "numeric fixed(4)", "Payment Terms": "numeric fixed(0)"},
        [["All Channels", "", "", "CH", "All", "", ""]]
        + [[n, "All Channels", 1, c, s, num(f, 4), t] for n, c, s, f, t, _ in CHANNELS])

    dim("Account", {"Account Type": "text", "Source": "text", "Sign": "numeric fixed(0)",
                    "Favourable When": "text", "FX Rate Type": "text"},
        [[n, p, w if p else "", c, s, t, src, sg, fav, "Average Rate"] for n, c, s, p, w, t, src, sg, fav in ACCOUNTS])

    # Time: All Periods > FY > quarter > month.
    trows = [["All Periods", "", "", "ALL", "All", "", "", "", "", "", "", "", "", "", "", ""]]
    by_index = {name: i for i, name in enumerate(MONTH_NAMES)}
    for fy, y in FY.items():
        start, end = date(y, 7, 1), date(y + 1, 6, 30)
        fyi = list(FY).index(fy)
        prior = list(FY)[fyi - 1] if fyi > 0 else ""
        nxt = list(FY)[fyi + 1] if fyi + 1 < len(FY) else ""
        trows.append([fy, "All Periods", 1, fy, fy, prior, nxt, "", start.isoformat(), end.isoformat(),
                      (end - start).days + 1, "", "", "", "", fy])
        for q in range(4):
            qn = f"Q{q + 1} {fy}"
            qs = MONTHS[fyi * 12 + q * 3][1]
            qe = month_end(MONTHS[fyi * 12 + q * 3 + 2][1])
            gq = fyi * 4 + q
            allq = [f"Q{k % 4 + 1} {list(FY)[k // 4]}" for k in range(8)]
            trows.append([qn, fy, 1, f"{fy}-Q{q + 1}", f"Q{q + 1}", allq[gq - 1] if gq > 0 else "",
                          allq[gq + 1] if gq + 1 < 8 else "", "", qs.isoformat(), qe.isoformat(),
                          (qe - qs).days + 1, "", "", "", f"Q{q + 1}", fy])
    for i, (name, start, fy, fm) in enumerate(MONTHS):
        q = (fm - 1) // 3 + 1
        end = month_end(start)
        same_ly = MONTH_NAMES[i - 12] if i >= 12 else ""
        trows.append([name, f"Q{q} {fy}", 1, start.strftime("%Y-%m"), start.strftime("%b"),
                      MONTH_NAMES[i - 1] if i > 0 else "", MONTH_NAMES[i + 1] if i + 1 < len(MONTHS) else "",
                      same_ly, start.isoformat(), end.isoformat(), end.day, i + 1, start.month, fm, f"Q{q}", fy])
    kinds["Time"] = {"Code": "alias", "Short Name": "text", "Prior": "text", "Next": "text",
                     "Same Month Last Year": "text", "Start Date": "date", "End Date": "date",
                     "Days": "numeric fixed(0)", "Period Index": "numeric fixed(0)", "Month Number": "numeric fixed(0)",
                     "Fiscal Month": "numeric fixed(0)", "Fiscal Quarter": "text", "Fiscal Year": "text"}
    write_csv(out / "dimensions" / "Time.csv",
              ["element", "parent", "weight", "Code", "Short Name", "Prior", "Next", "Same Month Last Year",
               "Start Date", "End Date", "Days", "Period Index", "Month Number", "Fiscal Month",
               "Fiscal Quarter", "Fiscal Year"], trows)
    # Calendar Year from the start date: left to a rule or a lookup; the month's start date carries it.

    dim("Version", {"Version Type": "text", "FX Version": "text", "Compare To": "text"},
        [[n, "", "", c, s, t, fx, cmp] for n, c, s, t, fx, cmp in VERSIONS])
    dim("Currency", {"Currency Name": "text", "Symbol": "text", "ISO Number": "numeric fixed(0)"},
        [[n, "", "", c, s, nm, sym, iso] for n, c, s, nm, sym, iso in CURRENCIES])  # flat: currencies never add up
    for name, items in (("Sales Measure", SALES_MEASURES), ("FX Measure", FX_MEASURES)):
        dim(name, {"Unit": "text", "Input": "numeric fixed(0)"}, [[n, "", "", c, s, u, i] for n, c, s, u, i in items])
    return kinds


# ---------------------------------------------------------------- numbers

def season(hemisphere: str, category: str, fiscal_month: int) -> float:
    """Demand by month, 1.0 on average: tents in summer, apparel in winter, packs a little of both
    and a December peak. Fiscal month 1 is July."""
    cal = (fiscal_month + 5) % 12 + 1  # calendar month
    summer = {12, 1, 2} if hemisphere == "South" else {6, 7, 8}
    shoulder = {11, 3} if hemisphere == "South" else {5, 9}
    winter = {6, 7, 8} if hemisphere == "South" else {12, 1, 2}
    if category == "Tents":
        f = 1.7 if cal in summer else 1.2 if cal in shoulder else 0.6 if cal in winter else 0.8
    elif category == "Apparel":
        f = 1.6 if cal in winter else 0.65 if cal in summer else 1.0
    else:
        f = 1.15 if cal in summer else 0.95
    if cal == 12:
        f *= 1.35  # gifts
    return f


def fx_paths(rng: random.Random) -> dict:
    """Average and closing rates (AUD per unit) by version, currency and month."""
    rates = {}
    for cur, start in (("GBP", 1.94), ("USD", 1.51)):
        avg, close, level = {}, {}, start
        for name in MONTH_NAMES[:17]:  # actual months, Jul-25 to Nov-26
            prev = level
            level = level * (1 + rng.gauss(0.0, 0.012))
            avg[name], close[name] = (prev + level) / 2, level
        rates[("Actual", cur)] = (avg, close)
        jun = close["Jun-26"]
        rates[("Budget", cur)] = ({m: jun for m in MONTH_NAMES[12:]}, {m: jun for m in MONTH_NAMES[12:]})
        nov = close[CLOSED_THROUGH]
        fa = {m: (avg[m] if m in avg else nov) for m in MONTH_NAMES[12:]}
        fc = {m: (close[m] if m in close else nov) for m in MONTH_NAMES[12:]}
        rates[("Forecast", cur)] = (fa, fc)
    return rates


def generate(out: Path) -> dict:
    rng = random.Random(SEED)
    kinds = dimensions(out)
    (out / "attributes.json").write_text(json.dumps(kinds, indent=2) + "\n")

    rates = fx_paths(rng)
    closed = MONTH_NAMES.index(CLOSED_THROUGH)  # index of the last closed month
    fy27 = MONTH_NAMES[12:]

    def rate(version, cur, month, kind=0):
        return 1.0 if cur == "AUD" else rates[(version, cur)][kind][month]

    sales, units_of = [], {}
    # Actual: FY26 in full and FY27 to the close. The story: FY27 tracks a little under last year
    # on most products; Headwind Shell does well in a wet northern winter; Blue Sky Pavilion,
    # launched in September, sells a fraction of what the Budget hoped.
    actual_growth = {"Headwind Shell": 0.22, "Blue Sky Pavilion": 0.0, "Carry Forward Duffel": -0.25}
    for ent, _, _, cur, _, _, hemi, _, _, size in ENTITIES:
        for prod, _, _, cat, _, lp, launch, _, base, _ in PRODUCTS:
            for ch, _, _, factor, _, share in CHANNELS:
                for i, (m, _, fy, fm) in enumerate(MONTHS[:closed + 1]):
                    if base == 0 and not (launch and i >= MONTH_NAMES.index(launch)):
                        continue
                    b = base if base else 18  # a launch's first months
                    g = 1.0 if fy == "FY26" else 1.0 + actual_growth.get(prod, rng.uniform(-0.06, 0.01))
                    if prod == "Headwind Shell" and hemi == "South" and fy == "FY27":
                        g = 1.04
                    u = b * size * share * season(hemi, cat, fm) * g * rng.uniform(0.92, 1.08)
                    u = max(0, round(u))
                    price = lp * factor * (1.0 if fy == "FY26" else 1.03) * rng.uniform(0.96, 1.0) / rate("Actual", cur, m)
                    units_of[("Actual", ent, prod, ch, m)] = (u, price)
    # Budget FY27, set before the year: last year's month plus growth by category, flat in the
    # first half and steep in the second (the hockey stick), new launches from their month.
    growth = {"Tents": 0.08, "Packs": 0.05, "Apparel": 0.06}
    launch_units = {"Hockey Stick Dome": 160, "Blue Sky Pavilion": 45, "Plug Number Beanie": 600}
    for ent, _, _, cur, _, _, hemi, _, _, size in ENTITIES:
        for prod, _, _, cat, _, lp, launch, status, base, _ in PRODUCTS:
            for ch, _, _, factor, _, share in CHANNELS:
                for i, m in enumerate(fy27):
                    fm = i + 1
                    if status == "Discontinued" and fm > 6:
                        continue
                    if launch:
                        if MONTH_NAMES.index(m) < MONTH_NAMES.index(launch):
                            continue
                        b = launch_units[prod]
                    else:
                        ly = units_of.get(("Actual", ent, prod, ch, MONTH_NAMES[12 + i - 12]))
                        b = None if ly is None else ly[0] / (size * share * season(hemi, cat, fm))
                        if b is None:
                            continue
                    stick = 1.0 + (0.01 if fm <= 6 else 0.01 + 0.04 * (fm - 6)) + growth[cat]
                    u = round(b * size * share * season(hemi, cat, fm) * (stick if not launch else 1.0))
                    price = lp * factor * 1.03 / rate("Budget", cur, m)
                    units_of[("Budget", ent, prod, ch, m)] = (u, price)
    # Forecast: the closed months are the actuals; Dec to Jun stay empty (the agent's task).
    for (v, ent, prod, ch, m), up in list(units_of.items()):
        if v == "Actual" and m in fy27:
            units_of[("Forecast", ent, prod, ch, m)] = up
    for (v, ent, prod, ch, m), (u, price) in sorted(units_of.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2], kv[0][3], MONTH_NAMES.index(kv[0][4]))):
        sales.append([ent, prod, ch, m, v, "Units", u])
        sales.append([ent, prod, ch, m, v, "Price", num(price)])
    write_csv(out / "data" / "Sales.csv", ["Entity", "Product", "Channel", "Time", "Version", "Sales Measure", "value"], sales)

    # Revenue by version, entity and month (local), for freight and the summary.
    rev = {}
    for (v, ent, prod, ch, m), (u, price) in units_of.items():
        rev[(v, ent, m)] = rev.get((v, ent, m), 0.0) + u * price

    pnl, opex_of = [], {}
    for ent, _, _, cur, _, _, _, _, _, size in ENTITIES:
        scale = size / (1.0 if cur == "AUD" else rate("Actual", cur, "Jul-25"))
        for acct, base in OPEX_BASE.items():
            for i, (m, _, fy, fm) in enumerate(MONTHS):
                for v in ("Actual", "Budget", "Forecast"):
                    if v == "Actual" and i > closed:
                        continue
                    if v == "Budget" and fy == "FY26":
                        continue
                    if v == "Forecast" and (fy == "FY26" or i > closed):
                        continue
                    src = "Actual" if v == "Forecast" else v
                    if acct == "Freight":
                        val = rev.get((src, ent, m), 0.0) * FREIGHT_SHARE
                    else:
                        val = base * scale
                        if src == "Budget":
                            val *= 1.06
                            if acct == "Marketing" and fm >= 7:
                                val *= 1.8  # the launches' campaigns: the stick needs a push
                        elif fy == "FY27":
                            val *= 1.05 * (1.25 if acct == "Travel" else 1.0)
                    if src == "Actual" and acct not in ("Depreciation", "Interest"):
                        r = random.Random(f"{SEED}-{ent}-{acct}-{m}")
                        val *= r.uniform(0.94, 1.06)
                    pnl.append([ent, acct, m, v, cur, num(val)])  # in the entity's own currency
                    opex_of[(v, ent, acct, m)] = float(num(val))
    write_csv(out / "data" / "PnL.csv", ["Entity", "Account", "Time", "Version", "Currency", "value"], pnl)

    fx = []
    for v in ("Actual", "Budget", "Forecast"):
        ms = MONTH_NAMES[:closed + 1] if v == "Actual" else fy27
        for cur, *_ in CURRENCIES:
            for m in ms:
                for kind, meas in enumerate(("Average Rate", "Closing Rate")):
                    fx.append([cur, m, v, meas, num(rate(v, cur, m, kind), 6)])
    write_csv(out / "data" / "FX.csv", ["Currency", "Time", "Version", "FX Measure", "value"], fx)
    return {"rev": rev, "rates": rate, "units": units_of, "counts": {"Sales": len(sales), "PnL": len(pnl), "FX": len(fx)}, "opex": opex_of}


def summary(g: dict) -> str:
    rev, rate, units = g["rev"], g["rates"], g["units"]
    closed = MONTH_NAMES.index(CLOSED_THROUGH)
    fy27 = MONTH_NAMES[12:]
    cur_of = {e[0]: e[3] for e in ENTITIES}

    def aud(v, months, fxv=None):
        return sum(rev.get((v, e, m), 0.0) * rate(fxv or v, cur_of[e], m) for e in cur_of for m in months)

    lines = [f"Input cells: {sum(g['counts'].values()):,} ({', '.join(f'{k} {n:,}' for k, n in g['counts'].items())})", ""]
    ytd = fy27[:closed - 11]
    b, a = aud("Budget", ytd), aud("Actual", ytd)
    lines.append(f"Revenue, Jul to Nov FY27 (AUD):  Budget {b:,.0f}   Actual {a:,.0f}   {100 * (a / b - 1):+.1f}%")
    h1, h2 = aud("Budget", fy27[:6]), aud("Budget", fy27[6:])
    ly1, ly2 = aud("Actual", MONTH_NAMES[:6]), aud("Actual", MONTH_NAMES[6:12])
    lines.append(f"Budget FY27 revenue by half (AUD):  H1 {h1:,.0f} ({100 * (h1 / ly1 - 1):+.1f}% on FY26)   "
                 f"H2 {h2:,.0f} ({100 * (h2 / ly2 - 1):+.1f}% on FY26)  <- the hockey stick")
    cost = {p[0]: p[4] for p in PRODUCTS}
    opex = g["opex"]

    def pl(v, months, fxv=None):
        r = aud(v, months, fxv)
        c = sum(u * cost[p] for (vv, e, p, ch, m), (u, _) in units.items() if vv == v and m in months)
        o = sum(val * rate(fxv or v, cur_of[e], m) for (vv, e, a, m), val in opex.items()
                if vv == v and m in months and a not in ("Interest",))
        return r, c, o, r - c - o

    lines.append("")
    lines.append("P&L (AUD):                 Revenue      COGS   GM %     Opex+Dep       EBIT   EBIT %")
    for label, v, ms in (("FY26 Actual", "Actual", MONTH_NAMES[:12]), ("FY27 Budget", "Budget", fy27),
                         ("FY27 Budget H1", "Budget", fy27[:6]), ("FY27 Budget H2", "Budget", fy27[6:]),
                         ("Jul-Nov FY27 Budget", "Budget", ytd), ("Jul-Nov FY27 Actual", "Actual", ytd)):
        r, c, o, e = pl(v, ms)
        lines.append(f"  {label:22} {r:12,.0f} {c:10,.0f} {100 * (r - c) / r:5.1f}% {o:12,.0f} {e:10,.0f} {100 * e / r:6.1f}%")
    lines.append("")
    lines.append("By product, Jul to Nov FY27 (units, all entities and channels): Budget, Actual, gap")
    for prod, *_ in PRODUCTS:
        bu = sum(u for (v, e, p, c, m), (u, _) in units.items() if v == "Budget" and p == prod and m in ytd)
        au = sum(u for (v, e, p, c, m), (u, _) in units.items() if v == "Actual" and p == prod and m in ytd)
        gap = f"{100 * (au / bu - 1):+.0f}%" if bu else "(not launched)"
        lines.append(f"  {prod:24} {bu:8,} {au:8,}  {gap}")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    result = generate(Path(sys.argv[1]))
    if "--summary" in sys.argv:
        print(summary(result))
