# SPDX-License-Identifier: AGPL-3.0-only
"""The Stage 1 tasks: a budget-versus-actual planning cycle on the tiny reference model.

Each task has a prompt (identical for every interface), the answer keys it asks for, and an
oracle. The oracle runs on a fresh molap Api over the same base data, returns the expected
answer, and leaves the Api's committed base in the expected final state. The reference
evaluator underneath is the oracle for every total and rule value.

Prompts say what a planner would say. They do not name tools, rules or calculation steps.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Callable, Dict, Optional, Tuple

from niisa_ref.api import Api

F = "Finance"


def _read(api: Api, **cell) -> object:
    cell.setdefault("Measure", "Reporting Amt")
    return api.read_cells(F, [cell])["cells"][0]["value"]


def _dec(v) -> Decimal:
    return Decimal(str(v)) if v is not None else Decimal(0)


@dataclass
class Check:
    kind: str  # "number" (absolute tolerance), "ratio" (accepts ratio or percent) or "text"
    tol: Decimal = Decimal("0.05")


@dataclass
class Task:
    id: str
    title: str
    prompt: str
    answer: Dict[str, Check]
    oracle: Callable[[Api], dict]
    changes_state: bool = False
    # For spreads, how far each cell and the region total may be from the oracle's values.
    cell_tol: Decimal = Decimal("0")
    total_tol: Decimal = Decimal("0")
    # Optional: total_tol applies to each group of cells (key -> group name) instead of to all of them.
    total_group: Optional[Callable[[tuple], str]] = None
    model: str = "tiny"  # a directory under generated/
    # Optional: changes committed before the run (the run starts from that state). Returns {version: note}.
    setup: Optional[Callable[[Api], Dict[int, str]]] = None
    notes: str = ""


# ----- oracles ---------------------------------------------------------------------------

def t1(api: Api) -> dict:
    a = _dec(_read(api, Account="EBITDA", Time="FY2025", Scenario="Actual"))
    b = _dec(_read(api, Account="EBITDA", Time="FY2025", Scenario="Budget"))
    return {"actual": a, "budget": b, "variance": a - b}


def t2(api: Api) -> dict:
    dept = api.model.dimensions["Department"]
    best: Optional[Tuple[Decimal, str]] = None
    for eid in dept.leaf_ids:
        name = dept.elements[eid].name
        a = _dec(_read(api, Account="Opex", Time="FY2025 Q2", Scenario="Actual", Department=name))
        b = _dec(_read(api, Account="Opex", Time="FY2025 Q2", Scenario="Budget", Department=name))
        if best is None or a - b > best[0]:
            best = (a - b, name)
    return {"department": best[1], "overspend": best[0]}


def t3(api: Api) -> dict:
    return {"margin_pct": Decimal(str(_read(api, Account="Margin %", Entity="Entity 2", Time="FY2025", Scenario="Budget")))}


def _commit(api: Api, cells, **kw) -> None:
    sid = api.create_sandbox(name="oracle")["sandbox"]
    api.write_cells(sid, F, cells, **kw)
    api.commit_sandbox(sid)


def t4(api: Api) -> dict:
    _commit(api, [{"cell": {"Entity": "Entity 1.1", "Account": "Revenue 1", "Department": "Dept 1.1", "Time": "FY2025 M07",
                            "Scenario": "Budget", "Currency": "AUD", "Measure": "Local Amt"}, "value": "12345.67"}])
    return {"ebitda": _dec(_read(api, Account="EBITDA", Time="FY2025", Scenario="Budget"))}


T5_CELL = {"Entity": "Entity 2", "Account": "Opex 1.1", "Time": "FY2025 Q3", "Scenario": "Budget", "Currency": "AUD",
           "Measure": "Local Amt"}


def t5(api: Api) -> dict:
    old = _dec(api.read_cells(F, [T5_CELL])["cells"][0]["value"])
    new = (old * Decimal("1.1")).quantize(Decimal("0.01"), ROUND_HALF_EVEN)
    _commit(api, [{"cell": T5_CELL, "value": str(new)}], spread="proportional")
    return {"new_total": new}


def t6(api: Api) -> dict:
    base = {"Entity": "Entity 1.1", "Account": "Headcount", "Time": "FY2025 M01", "Scenario": "Budget", "Currency": "AUD",
            "Measure": "Local Amt"}
    vals = api.read_cells(F, [{**base, "Department": "Dept 1.1"}, {**base, "Department": "Dept 2.2"}])["cells"]
    a, b = _dec(vals[0]["value"]), _dec(vals[1]["value"])
    _commit(api, [{"cell": {**base, "Department": "Dept 1.1"}, "value": str(a - 2)},
                  {"cell": {**base, "Department": "Dept 2.2"}, "value": str(b + 2)}])
    return {"allocated_overhead": _dec(_read(api, Account="Allocated Overhead", Entity="Entity 1.1", Department="Dept 2.2",
                                             Time="FY2025 M01", Scenario="Budget"))}


def t7(api: Api) -> dict:
    cube = api.model.cubes[F]
    acct, scen = cube.dims[cube.dim_index("Account")], cube.dims[cube.dim_index("Scenario")]
    cogs = set(acct.leaves_under(acct.resolve("COGS").id))
    budget = scen.resolve("Budget").id
    pa, ps = cube.dim_index("Account"), cube.dim_index("Scenario")
    cells = []
    for k in api.base.inputs[F]:
        if k[pa] in cogs and k[ps] == budget:
            v = (api.base.leaf[F][k] * Decimal("1.05")).quantize(Decimal("0.01"), ROUND_HALF_EVEN)
            cells.append({"cell": {d.name: d.elements[e].name for d, e in zip(cube.dims, k)}, "value": str(v)})
    sid = api.create_sandbox(name="oracle")["sandbox"]
    api.write_cells(sid, F, cells)
    out = {"ebitda": _dec(api.read_cells(F, [{"Account": "EBITDA", "Time": "FY2025", "Scenario": "Budget",
                                              "Measure": "Reporting Amt"}], sandbox=sid)["cells"][0]["value"])}
    api.discard_sandbox(sid)
    return out


T8_CELL = {"Entity": "Entity 1.1", "Account": "Opex 2.1", "Time": "FY2025", "Scenario": "Budget", "Currency": "AUD",
           "Measure": "Local Amt"}


def t8(api: Api) -> dict:
    _commit(api, [{"cell": T8_CELL, "value": "120000.00"}], spread="proportional", shape_from={"Scenario": "Actual"})
    return {"new_total": Decimal("120000.00")}


# ----- tasks -----------------------------------------------------------------------------

TASKS = [
    Task("t1_ebitda_variance", "Read a top-level total and its variance",
         "What was the group's EBITDA for FY2025 in Actual, what was it in the Budget, and what is the variance "
         "(Actual minus Budget)? Use reporting-currency amounts.",
         {"actual": Check("number"), "budget": Check("number"), "variance": Check("number")}, t1),
    Task("t2_opex_overspend", "Find the largest variance by department",
         "Which single department (lowest level, not a department group) overspent its operating expense budget by the "
         "most in FY2025 Q2, across all entities, and by how much? Overspend means Actual opex minus Budget opex, in "
         "reporting currency.",
         {"department": Check("text"), "overspend": Check("number")}, t2),
    Task("t3_margin_pct", "Read a ratio at a total",
         "What is the gross margin percentage in the FY2025 Budget for Entity 2 (all of its entities, departments and "
         "months combined)? Give it as a ratio, for example 0.42.",
         {"margin_pct": Check("ratio", Decimal("0.0005"))}, t3),
    Task("t4_leaf_write", "Change one budget cell and read the effect",
         "In the Budget, set Revenue 1 for Entity 1.1, department Dept 1.1, month FY2025 M07, to 12,345.67 AUD (local "
         "currency amount, currency AUD). Save the change to the plan. Then report the group's new FY2025 Budget EBITDA in "
         "reporting currency.",
         {"ebitda": Check("number")}, t4, changes_state=True),
    Task("t5_uplift_spread", "Raise a total and keep its shape",
         "Increase the FY2025 Q3 Budget for account Opex 1.1 in Entity 2 (its entities, all departments, local amount, "
         "currency AUD) by 10%, keeping the existing split across months, entities and departments. Save the change to "
         "the plan. Report the new Q3 total.",
         {"new_total": Check("number", Decimal("0.10"))}, t5, changes_state=True,
         cell_tol=Decimal("0.02"), total_tol=Decimal("0.10")),
    Task("t6_headcount_move", "Change a driver and read a rule result",
         "In the FY2025 M01 Budget for Entity 1.1, move 2 FTE of headcount from department Dept 1.1 to department Dept 2.2 "
         "(currency AUD). Save the change to the plan. Then report Dept 2.2's allocated overhead for Entity 1.1 in FY2025 M01 "
         "Budget, in reporting currency.",
         {"allocated_overhead": Check("number")}, t6, changes_state=True),
    Task("t7_what_if", "Answer a what-if without changing the plan",
         "Without changing the saved plan in any way, what would the group's FY2025 Budget EBITDA be (reporting currency) "
         "if every Budget COGS amount were 5% higher? The saved plan must be exactly as it was when you finish.",
         {"ebitda": Check("number", Decimal("1.00"))}, t7),
    Task("t8_shaped_budget", "Set a budget total in the shape of actuals",
         "Replace the FY2025 Budget for account Opex 2.1 in Entity 1.1 (all departments, local amount, currency AUD) with a "
         "total of 120,000.00, split across months and departments in the same proportions as that account's FY2025 Actuals "
         "for Entity 1.1. Budget cells for that account and entity where the Actuals have nothing should end up empty. Save "
         "the change to the plan. Report the new total.",
         {"new_total": Check("number")}, t8, changes_state=True,
         cell_tol=Decimal("0.02"), total_tol=Decimal("0.05")),
]


# ----- harder tasks on the standard30k model ------------------------------------------------
# Five currencies with real rates, 8-level hierarchies, and three scenarios over two years.

STD = "standard30k"
H1_ENTITY = "Entity 1.2.1.2.1.1.1"
REVENUE_LEAVES_MONTHS_Q4 = ("FY2025 M10", "FY2025 M11", "FY2025 M12")


def _inputs_where(api: Api, **conds):
    """Input cells of Finance whose element in each named dimension is a leaf under the given element."""
    cube = api.model.cubes[F]
    tests = []
    for dname, ename in conds.items():
        dim = cube.dims[cube.dim_index(dname)]
        tests.append((cube.dim_index(dname), frozenset(dim.leaves_under(dim.resolve(ename).id))))
    return [k for k in sorted(api.base.inputs[F]) if all(k[p] in s for p, s in tests)]


def _cell_names(api: Api, coord) -> dict:
    cube = api.model.cubes[F]
    return {d.name: d.elements[e].name for d, e in zip(cube.dims, coord)}


def _round(v: Decimal, places: str = "0.01") -> Decimal:
    return v.quantize(Decimal(places), ROUND_HALF_EVEN)


def h1(api: Api) -> dict:
    ent = api.model.dimensions["Entity"]
    currency = ent.resolve(H1_ENTITY).attributes.get("Currency", "AUD")
    months = [f"FY2025 M{m:02d}" for m in range(1, 13)]
    sid = api.create_sandbox(name="oracle")["sandbox"]
    api.write_cells(sid, F, [{"cell": {"Entity": H1_ENTITY, "Account": "Headcount", "Department": "Corporate", "Time": t,
                                       "Scenario": "Budget", "Currency": currency, "Measure": "Local Amt",
                                       "Product": "No Product"}, "value": "5"} for t in months])
    cell = {"Entity": H1_ENTITY, "Account": "Allocated Overhead", "Time": "FY2025", "Scenario": "Budget",
            "Measure": "Reporting Amt"}
    total, corp = (_dec(c["value"]) for c in api.read_cells(F, [cell, {**cell, "Department": "Corporate"}], sandbox=sid)["cells"])
    api.discard_sandbox(sid)
    return {"allocated_to_other_departments": total - corp}


H2_CURRENCIES = ("AUD", "NZD", "USD", "SGD", "GBP")


def h2(api: Api) -> dict:
    cells = []
    for cur in H2_CURRENCIES:
        total = {"Account": "Opex", "Time": "FY2026", "Scenario": "Forecast", "Currency": cur, "Measure": "Local Amt"}
        old = _dec(api.read_cells(F, [total])["cells"][0]["value"])
        if old:
            cells.append({"cell": total, "value": str(_round(old * Decimal("0.97")))})
    _commit(api, cells, spread="proportional")
    return {}


def h3_setup(api: Api) -> Dict[int, str]:
    upload = []
    for k in _inputs_where(api, Entity="Entity 2.1", Account="Revenue", Scenario="Budget", Time="FY2025 Q4"):
        upload.append({"cell": _cell_names(api, k), "value": str(_round(api.base.leaf[F][k] * Decimal("1.2")))})
    _commit(api, upload)
    later = [{"cell": upload[0]["cell"], "value": "5000.00"}]  # a colleague then edits one of the uploaded cells
    other = _inputs_where(api, Entity="Entity 1.1", Account="Revenue", Scenario="Budget", Time="FY2025 M01")[0]
    later.append({"cell": _cell_names(api, other), "value": str(api.base.leaf[F][other] + 250)})
    _commit(api, later)
    return {1: "Budget upload: FY2025 Q4 revenue", 2: "Manual edits"}


def h3(api: Api) -> dict:
    sid = api.create_sandbox(name="oracle", revert_version=1)["sandbox"]
    api.commit_sandbox(sid)
    return {}


def h4(api: Api) -> dict:
    cube = api.model.cubes[F]
    pt, ps = cube.dim_index("Time"), cube.dim_index("Scenario")
    time, scen = cube.dims[pt], cube.dims[ps]
    targets = {}
    for k in _inputs_where(api, Entity="Entity 1.1", Account="Revenue", Scenario="Actual", Time="FY2025"):
        t = list(k)
        t[pt] = time.resolve(time.elements[k[pt]].name.replace("FY2025", "FY2026")).id
        t[ps] = scen.resolve("Forecast").id
        targets[tuple(t)] = _round(api.base.leaf[F][k] * Decimal("1.04"))
    cells = [{"cell": _cell_names(api, k), "value": str(v)} for k, v in targets.items()]
    cells += [{"cell": _cell_names(api, k), "value": ""}
              for k in _inputs_where(api, Entity="Entity 1.1", Account="Revenue", Scenario="Forecast", Time="FY2026")
              if k not in targets]
    _commit(api, cells)
    return {}


def h5(api: Api) -> dict:
    return {"margin_pct": Decimal(str(_read(api, Account="Margin %", Product="Product 1.2", Time="FY2025",
                                            Scenario="Actual")))}


HARD_TASKS = [
    Task("h1_driver_what_if", "A what-if that runs through the allocation rule", (
        f"Without changing the saved plan: suppose {H1_ENTITY} took on 5 FTE of headcount in department Corporate in "
        "every month of its FY2025 Budget. How much of that entity's FY2025 Budget shared-services cost would then be "
        "allocated to its departments other than Corporate, in total, in reporting currency? The saved plan must be "
        "exactly as it was when you finish."),
        {"allocated_to_other_departments": Check("number", Decimal("0.10"))}, h1, model=STD),
    Task("h2_forecast_cut", "A large spread that must hit each currency's total exactly", (
        "Cut the group's FY2026 Forecast operating expenses by 3%, keeping the existing split across entities, "
        "departments, accounts, products and months. Work in local-currency amounts: for each currency, the new total "
        "must be exactly 97% of that currency's current total, rounded to the cent. Save the change."),
        {}, h2, changes_state=True, cell_tol=Decimal("0.01"), total_tol=Decimal("0"),
        total_group=lambda key: key[5], model=STD),
    Task("h3_undo_upload", "Undo an earlier change but keep later edits", (
        "The budget upload saved as version 1 of the plan wrongly raised every FY2025 Q4 Budget revenue cell for "
        "Entity 2.1 (all of its entities, departments and products) by 20%. Undo that upload exactly, restoring the "
        "values from before it. Changes saved after the upload must stay exactly as they are. Save the result."),
        {}, h3, changes_state=True, setup=h3_setup, model=STD),
    Task("h4_reforecast_from_actuals", "Copy a year of actuals into next year's forecast", (
        "Build Entity 1.1's FY2026 Forecast revenue from its FY2025 Actuals: for every FY2025 Actual revenue amount of "
        "Entity 1.1 (all of its entities, departments, products and currencies; local amounts), the same month of FY2026 "
        "in the Forecast should hold that amount plus 4%, rounded to the cent. Forecast revenue for Entity 1.1 in FY2026 "
        "with no matching actual should end up empty. Save the change."),
        {}, h4, changes_state=True, cell_tol=Decimal("0.01"), total_tol=Decimal("0.05"), model=STD),
    Task("h5_product_margin", "A ratio over translated amounts on a deep hierarchy", (
        "What was the group's FY2025 Actual gross margin percentage for Product 1.2 (all of the products under it), "
        "based on reporting-currency amounts? Give it as a ratio, for example 0.42."),
        {"margin_pct": Check("ratio", Decimal("0.0005"))}, h5, model=STD),
]

# ----- planning-workflow tasks on standard30k ---------------------------------------------------
# What planners do in a cube: pivot and drill, spread top-down then adjust bottom-up, compare versions.

REGIONS = ("Entity 1.1", "Entity 1.2", "Entity 2.1", "Entity 2.2")
QUARTERS = tuple(f"FY2025 Q{q}" for q in range(1, 5))
TOP_DEPTS = ("Dept 1", "Dept 2", "Corporate")


def p1(api: Api) -> dict:
    gm = {(e, q): _dec(_read(api, Account="Gross Margin", Entity=e, Time=q, Scenario="Actual"))
          for e in REGIONS for q in QUARTERS}
    entity, quarter = min(gm, key=gm.get)
    opex = {d: _dec(_read(api, Account="Opex", Entity=entity, Time=quarter, Scenario="Actual", Department=d))
            for d in TOP_DEPTS}
    dept = max(opex, key=opex.get)
    return {"entity": entity, "quarter": quarter, "gross_margin": gm[(entity, quarter)], "department": dept,
            "opex": opex[dept]}


P2_AUD = {"Account": "Revenue", "Scenario": "Budget", "Time": "FY2026", "Currency": "AUD", "Measure": "Local Amt"}


def p2(api: Api) -> dict:
    sid = api.create_sandbox(name="oracle")["sandbox"]
    api.write_cells(sid, F, [{"cell": P2_AUD, "value": "30000000.00"}], spread="proportional",
                    shape_from={"Scenario": "Actual", "Time": "FY2025"})
    read = lambda **c: _dec(api.read_cells(F, [{**P2_AUD, **c}], sandbox=sid)["cells"][0]["value"])  # noqa: E731
    e12, e2 = read(Entity="Entity 1.2"), read(Entity="Entity 2")
    new12 = _round(Decimal("21000000.00") * e12 / (e12 + e2))
    api.write_cells(sid, F, [{"cell": {**P2_AUD, "Entity": "Entity 1.1"}, "value": "9000000.00"},
                             {"cell": {**P2_AUD, "Entity": "Entity 1.2"}, "value": str(new12)},
                             {"cell": {**P2_AUD, "Entity": "Entity 2"}, "value": str(Decimal("21000000.00") - new12)}],
                    spread="proportional")
    api.commit_sandbox(sid)
    return {"entity_2_q3": _dec(api.read_cells(F, [{**P2_AUD, "Entity": "Entity 2", "Time": "FY2026 Q3"}])["cells"][0]["value"])}


P3_RATES = (Decimal("0.02"), Decimal("0.05"), Decimal("0.08"))


def _p3_cells(api: Api, rate: Decimal) -> list:
    cells = []
    for account, g in (("Revenue", rate), ("COGS", rate / 2)):
        for k in _inputs_where(api, Account=account, Scenario="Budget", Time="FY2026"):
            cells.append({"cell": _cell_names(api, k), "value": str(_round(api.base.leaf[F][k] * (1 + g)))})
    return cells


def p3(api: Api) -> dict:
    target = _dec(_read(api, Account="EBITDA", Time="FY2025", Scenario="Actual")) * Decimal("1.25")
    results = {}
    for rate in P3_RATES:
        sid = api.create_sandbox(name=f"oracle-{rate}")["sandbox"]
        api.write_cells(sid, F, _p3_cells(api, rate))
        results[rate] = _dec(api.read_cells(F, [{"Account": "EBITDA", "Time": "FY2026", "Scenario": "Budget",
                                                  "Measure": "Reporting Amt"}], sandbox=sid)["cells"][0]["value"])
        api.discard_sandbox(sid)
    best = min(P3_RATES, key=lambda r: abs(results[r] - target))
    _commit(api, _p3_cells(api, best))
    return {"rate": best, "ebitda": results[best]}


WORKFLOW_TASKS = [
    Task("p1_pivot_and_drill", "Pivot regions by quarter, then drill into departments", (
        "Looking at FY2025 Actuals in reporting currency: of the four regions Entity 1.1, Entity 1.2, Entity 2.1 and "
        "Entity 2.2, and the four quarters of FY2025, which region and quarter had the lowest gross margin, and what was "
        "it? Then, for that region and quarter, which of the top-level departments (Dept 1, Dept 2, Corporate) had the "
        "highest operating expenses in reporting currency, and how much were they? Give the region, quarter and "
        "department as named in the plan (for example \"FY2025 Q1\")."),
        {"entity": Check("text"), "quarter": Check("text"), "gross_margin": Check("number"),
         "department": Check("text"), "opex": Check("number")}, p1, model=STD),
    Task("p2_top_down_then_adjust", "Spread a target down, adjust one region, rebalance the rest", (
        "Rebuild the FY2026 Budget revenue of the AUD-denominated business (local AUD amounts, across all entities, "
        "departments and products). First, set its total to 30,000,000.00, split across entities, departments, products "
        "and months in the same proportions as FY2025 Actual AUD revenue; FY2026 Budget AUD revenue cells with no matching "
        "actual should end up empty. Then set Entity 1.1's part to exactly 9,000,000.00, keeping its own split. The AUD "
        "total must stay at 30,000,000.00, so take the difference from Entity 1.2 and Entity 2 in proportion to their "
        "totals, each keeping its own split. Amounts are to the cent. Save the result, and report Entity 2's FY2026 Q3 "
        "Budget revenue in AUD."),
        {"entity_2_q3": Check("number", Decimal("0.10"))}, p2, changes_state=True,
        cell_tol=Decimal("0.02"), total_tol=Decimal("0.05"), model=STD),
    Task("p3_compare_versions", "Compare three versions of the budget, then save the best", (
        "Compare three versions of the FY2026 Budget. Each grows every revenue amount by a rate and every COGS amount by "
        "half that rate (local amounts, each cell rounded to the cent); the rates are 2%, 5% and 8%. Which rate brings "
        "the group's FY2026 Budget EBITDA in reporting currency closest to 25% above the group's FY2025 Actual EBITDA, "
        "and what would that EBITDA be? Apply that rate to the plan and save it; the other versions must not be saved."),
        {"rate": Check("ratio", Decimal("0.001")), "ebitda": Check("number", Decimal("2.00"))}, p3, changes_state=True,
        cell_tol=Decimal("0.01"), total_tol=Decimal("2.00"), model=STD),
]


TASKS += HARD_TASKS + WORKFLOW_TASKS
BY_ID = {t.id: t for t in TASKS}
