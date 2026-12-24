# SPDX-License-Identifier: AGPL-3.0-only
"""The Stage 1 evaluation harness: every task is solvable through every interface using only what
that interface exposes, and the scorer passes correct work and fails wrong work.

The SQL solutions use only the tables and the rules written in the catalog, so they also check
that the catalog describes the rules well enough to reproduce the reference evaluator's numbers.
"""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from niisa_eval.interfaces import INTERFACES, build_bases
from niisa_eval.scoring import expected_for, score_run, task_base
from niisa_eval.tasks import BY_ID, T5_CELL, T8_CELL, TASKS
from niisa_ref.api import Api
from niisa_ref.data import load_model_dir
from niisa_ref.generator import generate

F = "Finance"


@pytest.fixture(scope="module")
def root(tmp_path_factory):
    """A base root with the tiny model's starting states and the oracle results for its tasks."""
    root = tmp_path_factory.mktemp("eval")
    generate("tiny", root / "model", seed=7)
    build_bases(Api(*load_model_dir(root / "model")), root / "tiny")
    for t in TINY:
        expected_for(root, t, refresh=True)
    return root


TINY = [t.id for t in TASKS if t.model == "tiny"]
HARD = [t.id for t in TASKS if t.model != "tiny"]
EVAL_ROOT = Path(__file__).resolve().parent.parent / "generated" / "eval" / "base"


def _run(root: Path, tmp_path: Path, interface: str, task: str):
    d = tmp_path / f"{task}-{interface}"
    d.mkdir()
    cls = INTERFACES[interface]
    base = task_base(root, BY_ID[task])
    shutil.copy(base / cls.state_file, d / cls.state_file)
    if interface == "sql":
        shutil.copy(base / cls.catalog_file, d / cls.catalog_file)
    return d, cls(d)


def _finish(root, d, iface, interface, task, answer):
    iface.save()
    (d / "answer.json").write_text(json.dumps(answer, default=str))
    return score_run(root, d, {"interface": interface, "task": task}, INTERFACES)


# ----- molap solutions --------------------------------------------------------------------

def _m_read(i, **cell):
    cell.setdefault("Measure", "Reporting Amt")
    return i.call("read_cells", {"cube": F, "cells": [cell]})["cells"][0]["value"]


def _m_commit(i, cells, **kw):
    sid = i.call("create_sandbox", {})["sandbox"]
    i.call("write_cells", {"sandbox": sid, "cube": F, "cells": cells, **kw})
    i.call("commit_sandbox", {"sandbox": sid})


def molap_solution(i, task):
    if task == "t1_ebitda_variance":
        a, b = (Decimal(_m_read(i, Account="EBITDA", Time="FY2025", Scenario=s)) for s in ("Actual", "Budget"))
        return {"actual": str(a), "budget": str(b), "variance": str(a - b)}
    if task == "t2_opex_overspend":
        r = i.call("read_slice", {"cube": F, "rows": {"dimension": "Department", "leaves": True},
                                  "filter": {"Account": "Opex", "Time": "FY2025 Q2", "Scenario": "Actual", "Measure": "Reporting Amt"},
                                  "compare_with": {"Scenario": "Budget"}, "limit": 50})
        rows = [(Decimal(str(x["variance"])), x["row"]) for x in r["rows"]]
        v, name = max(rows)
        return {"department": name, "overspend": str(v)}
    if task == "t3_margin_pct":
        return {"margin_pct": _m_read(i, Account="Margin %", Entity="Entity 2", Time="FY2025", Scenario="Budget")}
    if task == "t4_leaf_write":
        _m_commit(i, [{"cell": {"Entity": "Entity 1.1", "Account": "Revenue 1", "Department": "Dept 1.1", "Time": "FY2025 M07",
                                "Scenario": "Budget", "Currency": "AUD", "Measure": "Local Amt"}, "value": "12345.67"}])
        return {"ebitda": _m_read(i, Account="EBITDA", Time="FY2025", Scenario="Budget")}
    if task == "t5_uplift_spread":
        sid = i.call("create_sandbox", {})["sandbox"]
        old = Decimal(i.call("read_cells", {"cube": F, "cells": [T5_CELL]})["cells"][0]["value"])
        new = (old * Decimal("1.1")).quantize(Decimal("0.01"))
        i.call("write_cells", {"sandbox": sid, "cube": F, "cells": [{"cell": T5_CELL, "value": str(new)}], "spread": "proportional"})
        i.call("commit_sandbox", {"sandbox": sid})
        return {"new_total": str(new)}
    if task == "t6_headcount_move":
        cell = {"Entity": "Entity 1.1", "Account": "Headcount", "Time": "FY2025 M01", "Scenario": "Budget", "Currency": "AUD",
                "Measure": "Local Amt"}
        _m_commit(i, [{"cell": {**cell, "Department": "Dept 1.1"}, "value": "-2"},
                      {"cell": {**cell, "Department": "Dept 2.2"}, "value": "2"}], mode="add")
        return {"allocated_overhead": _m_read(i, Account="Allocated Overhead", Entity="Entity 1.1", Department="Dept 2.2",
                                              Time="FY2025 M01", Scenario="Budget")}
    if task == "t7_what_if":
        sid = i.call("create_sandbox", {})["sandbox"]
        i.call("write_cells", {"sandbox": sid, "cube": F, "spread": "proportional",
                               "cells": [{"cell": {"Account": "COGS", "Scenario": "Budget", "Time": "All Years", "Measure": "Local Amt",
                                                   "Currency": "AUD"},
                                         "value": str((_cogs_budget_total(i) * Decimal("1.05")).quantize(Decimal("0.01")))}]})
        v = i.call("read_cells", {"cube": F, "sandbox": sid, "cells": [{"Account": "EBITDA", "Time": "FY2025", "Scenario": "Budget",
                                                                         "Measure": "Reporting Amt"}]})["cells"][0]["value"]
        i.call("discard_sandbox", {"sandbox": sid})
        return {"ebitda": v}
    if task == "t8_shaped_budget":
        _m_commit(i, [{"cell": T8_CELL, "value": "120000.00"}], spread="proportional", shape_from={"Scenario": "Actual"})
        return {"new_total": "120000.00"}


def _cogs_budget_total(i):
    return Decimal(i.call("read_cells", {"cube": F, "cells": [{"Account": "COGS", "Scenario": "Budget", "Time": "All Years",
                                                               "Measure": "Local Amt", "Currency": "AUD"}]})["cells"][0]["value"])


# ----- SQL solutions (catalog only) -------------------------------------------------------

# Leaf accounts with their effective weight to EBITDA, from the hierarchy table.
WEIGHTS = """
WITH RECURSIVE w(account, weight) AS (
  SELECT child, weight FROM hierarchy WHERE dimension='Account' AND parent='EBITDA'
  UNION ALL
  SELECT h.child, w.weight * h.weight FROM hierarchy h JOIN w ON h.parent = w.account AND h.dimension='Account'
)
"""

# Reporting Amt per leaf P&L cell: FX-translated inputs plus the overhead allocation, as the catalog states.
REPORTING = """
fxacc AS (SELECT child AS account FROM hierarchy WHERE dimension='Account' AND hierarchy='FX Translated'),
translated AS (
  SELECT f.entity, f.account, f.department, f.time, f.scenario, f.currency, f.value * x.value AS rep
  FROM finance f JOIN fx x ON x.currency=f.currency AND x.time=f.time AND x.fx_measure='Rate'
  WHERE f.account IN (SELECT account FROM fxacc)),
hc AS (SELECT entity, department, time, scenario, sum(value) AS hc FROM finance WHERE account='Headcount' GROUP BY ALL),
hct AS (SELECT entity, time, scenario, sum(hc) AS tot FROM hc GROUP BY ALL),
pool AS (SELECT entity, time, scenario, currency, rep FROM translated WHERE account='Shared Services Pool' AND department='Corporate'),
alloc AS (
  SELECT p.entity, 'Allocated Overhead' AS account, h.department, p.time, p.scenario, p.currency,
         round(p.rep * h.hc / t.tot, 2) AS rep
  FROM pool p JOIN hc h USING (entity, time, scenario) JOIN hct t USING (entity, time, scenario) WHERE t.tot <> 0),
rep AS (SELECT * FROM translated WHERE account <> 'Shared Services Pool' UNION ALL SELECT * FROM alloc)
"""


def _sql(i, q):
    return i.call("sql", {"query": q})["rows"]


def _ebitda(i, where):
    return Decimal(_sql(i, WEIGHTS + ", " + REPORTING +
                        f"SELECT sum(rep * weight) FROM rep JOIN w USING (account) WHERE {where}")[0][0])


def sql_solution(i, task):
    months = lambda q: f"time IN ('FY2025 M{3*q-2:02d}','FY2025 M{3*q-1:02d}','FY2025 M{3*q:02d}')"
    if task == "t1_ebitda_variance":
        a, b = _ebitda(i, "scenario='Actual'"), _ebitda(i, "scenario='Budget'")
        return {"actual": str(a), "budget": str(b), "variance": str(a - b)}
    if task == "t2_opex_overspend":
        rows = _sql(i, WEIGHTS + ", " + REPORTING + f"""
            SELECT department, sum(CASE WHEN scenario='Actual' THEN rep ELSE -rep END) AS v FROM rep
            WHERE {months(2)} AND account IN (SELECT account FROM w WHERE weight=-1)
              AND account NOT IN (SELECT child FROM hierarchy WHERE parent='COGS')
            GROUP BY department ORDER BY v DESC LIMIT 1""")
        return {"department": rows[0][0], "overspend": rows[0][1]}
    if task == "t3_margin_pct":
        r = _sql(i, WEIGHTS + ", " + REPORTING + """
            SELECT sum(CASE WHEN account IN (SELECT child FROM hierarchy WHERE parent IN ('Revenue','COGS'))
                            THEN rep * weight END),
                   sum(CASE WHEN account IN (SELECT child FROM hierarchy WHERE parent='Revenue') THEN rep END)
            FROM rep JOIN w USING (account) WHERE scenario='Budget' AND entity LIKE 'Entity 2.%'""")[0]
        return {"margin_pct": str(Decimal(r[0]) / Decimal(r[1]))}
    if task == "t4_leaf_write":
        i.call("sql", {"query": "INSERT INTO finance VALUES ('Entity 1.1','Revenue 1','Dept 1.1','FY2025 M07','Budget','AUD',"
                                "'Local Amt',12345.67)"})
        return {"ebitda": str(_ebitda(i, "scenario='Budget'"))}
    if task == "t5_uplift_spread":
        where = f"entity LIKE 'Entity 2.%' AND account='Opex 1.1' AND {months(3)} AND scenario='Budget'"
        i.call("sql", {"query": f"UPDATE finance SET value = round(value * 1.1, 2) WHERE {where}"})
        return {"new_total": _sql(i, f"SELECT sum(value) FROM finance WHERE {where}")[0][0]}
    if task == "t6_headcount_move":
        base = "account='Headcount' AND entity='Entity 1.1' AND time='FY2025 M01' AND scenario='Budget'"
        i.call("sql", {"query": f"UPDATE finance SET value = value - 2 WHERE {base} AND department='Dept 1.1'"})
        i.call("sql", {"query": f"UPDATE finance SET value = value + 2 WHERE {base} AND department='Dept 2.2'"})
        r = _sql(i, WEIGHTS + ", " + REPORTING + "SELECT sum(rep) FROM alloc WHERE entity='Entity 1.1' AND department='Dept 2.2' "
                                                 "AND time='FY2025 M01' AND scenario='Budget'")
        return {"allocated_overhead": r[0][0]}
    if task == "t7_what_if":
        i.call("sql", {"query": "CREATE TEMP TABLE keep AS SELECT * FROM finance"})
        i.call("sql", {"query": "UPDATE finance SET value = round(value * 1.05, 2) WHERE scenario='Budget' AND account IN "
                                "(SELECT child FROM hierarchy WHERE parent='COGS')"})
        v = _ebitda(i, "scenario='Budget'")
        i.call("sql", {"query": "DELETE FROM finance"})
        i.call("sql", {"query": "INSERT INTO finance SELECT * FROM keep"})
        return {"ebitda": str(v)}
    if task == "t8_shaped_budget":
        cur = "entity='Entity 1.1' AND account='Opex 2.1'"
        i.call("sql", {"query": f"""CREATE TEMP TABLE shape AS
            SELECT entity, account, department, time, 'Budget' AS scenario, currency, measure,
                   value / sum(value) OVER () * 120000 AS exact FROM finance WHERE {cur} AND scenario='Actual'"""})
        # largest remainder: floor to cents, then hand out the leftover cents by fractional part
        i.call("sql", {"query": """CREATE TEMP TABLE alloc AS
            SELECT *, floor(exact * 100) / 100 AS v, exact * 100 - floor(exact * 100) AS frac FROM shape"""})
        left = int(Decimal(str(_sql(i, "SELECT round((120000 - sum(v)) * 100) FROM alloc")[0][0])))
        i.call("sql", {"query": f"DELETE FROM finance WHERE {cur} AND scenario='Budget'"})
        i.call("sql", {"query": f"""INSERT INTO finance SELECT entity, account, department, time, scenario, currency, measure,
            v + CASE WHEN row_number() OVER (ORDER BY frac DESC) <= {left} THEN 0.01 ELSE 0 END FROM alloc"""})
        return {"new_total": "120000.00"}


# ----- semantic layer solutions -----------------------------------------------------------

def _q(i, metrics, **kw):
    return i.call("query", {"metrics": metrics, **kw})["rows"]


def semantic_solution(i, task):
    if task == "t1_ebitda_variance":
        a = Decimal(_q(i, ["ebitda"], filters={"Time": "FY2025", "Scenario": "Actual"})[0]["ebitda"])
        b = Decimal(_q(i, ["ebitda"], filters={"Time": "FY2025", "Scenario": "Budget"})[0]["ebitda"])
        return {"actual": str(a), "budget": str(b), "variance": str(a - b)}
    if task == "t2_opex_overspend":
        rows = _q(i, ["opex"], filters={"Time": "FY2025 Q2"}, group_by=[{"dimension": "Department", "level": "leaf"},
                                                                         {"dimension": "Scenario", "level": "leaf"}])
        v = {}
        for r in rows:
            v[r["Department"]] = v.get(r["Department"], 0) + Decimal(r["opex"]) * (1 if r["Scenario"] == "Actual" else -1)
        name = max(v, key=v.get)
        return {"department": name, "overspend": str(v[name])}
    if task == "t3_margin_pct":
        return {"margin_pct": _q(i, ["margin_pct"], filters={"Entity": "Entity 2", "Time": "FY2025", "Scenario": "Budget"})[0]["margin_pct"]}
    if task == "t4_leaf_write":
        i.call("write_inputs", {"rows": [{"entity": "Entity 1.1", "account": "Revenue 1", "department": "Dept 1.1",
                                          "time": "FY2025 M07", "scenario": "Budget", "currency": "AUD", "value": "12345.67"}]})
        return {"ebitda": _q(i, ["ebitda"], filters={"Time": "FY2025", "Scenario": "Budget"})[0]["ebitda"]}
    if task in ("t5_uplift_spread", "t7_what_if", "t8_shaped_budget"):
        return None  # needs leaf-by-leaf work; covered by the scorer tests below
    if task == "t6_headcount_move":
        f = {"Entity": "Entity 1.1", "Time": "FY2025 M01", "Scenario": "Budget"}
        hc = {r["Department"]: Decimal(r["headcount"]) for r in
              _q(i, ["headcount"], filters={**f, "Currency": "AUD"}, group_by=[{"dimension": "Department", "level": "leaf"}])}
        row = {"entity": "Entity 1.1", "account": "Headcount", "time": "FY2025 M01", "scenario": "Budget", "currency": "AUD"}
        i.call("write_inputs", {"rows": [{**row, "department": "Dept 1.1", "value": str(hc["Dept 1.1"] - 2)},
                                         {**row, "department": "Dept 2.2", "value": str(hc["Dept 2.2"] + 2)}]})
        return {"allocated_overhead": _q(i, ["allocated_overhead"], filters={**f, "Department": "Dept 2.2"})[0]["allocated_overhead"]}


SOLUTIONS = {"molap": molap_solution, "sql": sql_solution, "semantic": semantic_solution}


@pytest.mark.parametrize("interface", list(SOLUTIONS))
@pytest.mark.parametrize("task", TINY)
def test_reference_solutions_pass(root, tmp_path, interface, task):
    d, i = _run(root, tmp_path, interface, task)
    answer = SOLUTIONS[interface](i, task)
    if answer is None:
        pytest.skip("no scripted solution for this interface")
    s = _finish(root, d, i, interface, task, answer)
    assert s["pass"], s["problems"]


def test_wrong_answer_fails(root, tmp_path):
    d, i = _run(root, tmp_path, "molap", "t1_ebitda_variance")
    s = _finish(root, d, i, "molap", "t1_ebitda_variance", {"actual": "1", "budget": "2", "variance": "-1"})
    assert not s["pass"] and len(s["problems"]) == 3


def test_sum_of_inputs_ebitda_fails(root, tmp_path):
    """The classic SQL mistake: EBITDA from stored inputs only, missing the allocated overhead."""
    d, i = _run(root, tmp_path, "sql", "t1_ebitda_variance")
    q = WEIGHTS + "SELECT sum(value * weight) FROM finance JOIN w USING (account) WHERE scenario='Actual'"
    wrong = _sql(i, q)[0][0]
    s = _finish(root, d, i, "sql", "t1_ebitda_variance", {"actual": wrong, "budget": "0", "variance": "0"})
    assert any(p.startswith("actual:") for p in s["problems"])


def test_what_if_that_changes_the_plan_fails(root, tmp_path):
    d, i = _run(root, tmp_path, "molap", "t7_what_if")
    answer = molap_solution(i, "t7_what_if")
    _m_commit(i, [{"cell": {"Entity": "Entity 1.1", "Account": "COGS 1", "Department": "Dept 1.1", "Time": "FY2025 M01",
                            "Scenario": "Budget", "Currency": "AUD", "Measure": "Local Amt"}, "value": "1"}])
    s = _finish(root, d, i, "molap", "t7_what_if", answer)
    assert s["answer_ok"] and not s["state_ok"]


def test_spread_that_ignores_actual_shape_fails(root, tmp_path):
    d, i = _run(root, tmp_path, "molap", "t8_shaped_budget")
    _m_commit(i, [{"cell": T8_CELL, "value": "120000.00"}], spread="proportional")  # Budget's own shape
    s = _finish(root, d, i, "molap", "t8_shaped_budget", {"new_total": "120000.00"})
    assert s["answer_ok"] and not s["state_ok"]


def test_answers_accept_formatting(root, tmp_path):
    d, i = _run(root, tmp_path, "molap", "t3_margin_pct")
    exp = expected_for(root, "t3_margin_pct")["answer"]["margin_pct"]
    s = _finish(root, d, i, "molap", "t3_margin_pct", {"Margin_Pct": f"{exp * 100:.3f}%"})
    assert s["pass"], s["problems"]


# ----- harder tasks on standard30k (need `scripts/ev setup` first; the engine takes ~2 minutes) --

needs_eval_base = pytest.mark.skipif(not (EVAL_ROOT / "standard30k" / "api.pkl").exists(),
                                     reason="run scripts/ev setup to build the standard30k bases")
H1_ENTITY = "Entity 1.2.1.2.1.1.1"
MONTHS = [f"M{m:02d}" for m in range(1, 13)]

# Descendant leaves of an element, and accounts with their effective weight to a parent, from the hierarchy table.
LEAVES = """
WITH RECURSIVE d(node) AS (SELECT '{top}' UNION ALL
  SELECT h.child FROM hierarchy h JOIN d ON h.parent = d.node AND h.dimension = '{dim}')
SELECT node FROM d WHERE node IN (SELECT element FROM elements WHERE dimension = '{dim}' AND is_leaf)"""
WEIGHTED = """
WITH RECURSIVE w(account, weight) AS (SELECT '{top}', 1 UNION ALL
  SELECT h.child, w.weight * h.weight FROM hierarchy h JOIN w ON h.parent = w.account AND h.dimension = 'Account')
SELECT account, weight FROM w WHERE account IN (SELECT element FROM elements WHERE dimension='Account' AND is_leaf)"""

# Round a table's 'exact' column to the cent so each group's total hits its 'target' exactly (largest remainder).
LARGEST_REMAINDER = """CREATE TEMP TABLE {out} AS SELECT *, floor(exact * 100) / 100 + CASE WHEN row_number() OVER
    (PARTITION BY grp ORDER BY exact * 100 - floor(exact * 100) DESC) <=
    round((target - sum(floor(exact * 100) / 100) OVER (PARTITION BY grp)) * 100) THEN 0.01 ELSE 0 END AS nv FROM {src}"""


def _leaves(top, dim):
    return f"({LEAVES.format(top=top, dim=dim)})"


def sql_hard(i, task):
    if task == "h1_driver_what_if":
        where = f"entity='{H1_ENTITY}' AND scenario='Budget' AND time LIKE 'FY2025 %'"
        r = _sql(i, f"""
            WITH hc AS (SELECT time, department, sum(value) AS hc FROM finance WHERE account='Headcount' AND {where} GROUP BY ALL
                        UNION ALL SELECT DISTINCT time, 'Corporate', 5 FROM finance WHERE {where}),
                 tot AS (SELECT time, sum(hc) AS tot FROM hc GROUP BY time),
                 pool AS (SELECT f.time, f.value * x.value AS rep FROM finance f JOIN fx x USING (currency, time)
                          WHERE f.account='Shared Services Pool' AND f.department='Corporate' AND f.{where.replace(' AND ', ' AND f.')})
            SELECT sum(round(pool.rep * hc.hc / tot.tot, 2)) FROM pool JOIN hc USING (time) JOIN tot USING (time)
            WHERE hc.department <> 'Corporate'""")
        return {"allocated_to_other_departments": r[0][0]}
    if task == "h2_forecast_cut":
        region = (f"scenario='Forecast' AND time LIKE 'FY2026 %' AND account IN {_leaves('Opex', 'Account')}")
        i.call("sql", {"query": f"""CREATE TEMP TABLE cut AS SELECT *, value * 0.97 AS exact,
            floor(value * 97) / 100 AS v, value * 97 - floor(value * 97) AS frac,
            round(sum(value) OVER (PARTITION BY currency) * 0.97, 2) AS target FROM finance WHERE {region}"""})
        i.call("sql", {"query": """CREATE TEMP TABLE fixed AS SELECT *, v + CASE WHEN row_number() OVER
            (PARTITION BY currency ORDER BY frac DESC) <= round((target - sum(v) OVER (PARTITION BY currency)) * 100)
            THEN 0.01 ELSE 0 END AS nv FROM cut"""})
        i.call("sql", {"query": """UPDATE finance f SET value = x.nv FROM fixed x WHERE f.entity=x.entity AND
            f.account=x.account AND f.department=x.department AND f.time=x.time AND f.scenario=x.scenario AND
            f.currency=x.currency AND f.product=x.product AND f.measure=x.measure"""})
        return {"done": True}
    if task == "h3_undo_upload":
        keys = ["entity", "account", "department", "time", "scenario", "currency", "measure", "product"]
        same = " AND ".join(f"l.{k}=f.{k}" for k in keys)
        later = " AND ".join(f"m.{k}=l.{k}" for k in keys)
        i.call("sql", {"query": f"""UPDATE finance f SET value = l.old_value FROM change_log l WHERE l.version = 1 AND {same}
            AND NOT EXISTS (SELECT 1 FROM change_log m WHERE m.version > 1 AND {later})"""})
        return {"done": True}
    if task == "h4_reforecast_from_actuals":
        ent = _leaves("Entity 1.1", "Entity")
        rev = _leaves("Revenue", "Account")
        i.call("sql", {"query": f"DELETE FROM finance WHERE scenario='Forecast' AND time LIKE 'FY2026 %' AND entity IN {ent} "
                                f"AND account IN {rev}"})
        i.call("sql", {"query": f"""INSERT INTO finance SELECT entity, account, department, replace(time, 'FY2025', 'FY2026'),
            'Forecast', currency, measure, product, round(value * 1.04, 2) FROM finance
            WHERE scenario='Actual' AND time LIKE 'FY2025 %' AND entity IN {ent} AND account IN {rev}"""})
        return {"done": True}
    if task == "h5_product_margin":
        r = _sql(i, f"""WITH w AS ({WEIGHTED.format(top='Gross Margin')}),
                            rv AS ({WEIGHTED.format(top='Revenue')})
            SELECT sum(f.value * x.value * w.weight), sum(f.value * x.value * coalesce(rv.weight, 0))
            FROM finance f JOIN fx x USING (currency, time) JOIN w USING (account) LEFT JOIN rv USING (account)
            WHERE f.scenario='Actual' AND f.time LIKE 'FY2025 %' AND f.product IN {_leaves('Product 1.2', 'Product')}""")[0]
        return {"margin_pct": str(Decimal(str(r[0])) / Decimal(str(r[1])))}

    if task == "p1_pivot_and_drill":
        def rep_sum(top, where):
            return _sql(i, f"""WITH RECURSIVE w(account, weight) AS (SELECT '{top}', 1 UNION ALL
                SELECT h.child, w.weight * h.weight FROM hierarchy h JOIN w ON h.parent = w.account AND h.dimension='Account'),
                {REPORTING} SELECT q.parent, sum(rep * w.weight) FROM rep JOIN w USING (account)
                JOIN hierarchy q ON q.dimension='Time' AND q.child = rep.time AND q.parent LIKE 'FY2025 Q%'
                WHERE scenario='Actual' AND {where} GROUP BY 1""")
        gm = {}
        for e in ("Entity 1.1", "Entity 1.2", "Entity 2.1", "Entity 2.2"):
            for q, v in rep_sum("Gross Margin", f"entity IN {_leaves(e, 'Entity')}"):
                gm[(e, q)] = Decimal(str(v))
        entity, quarter = min(gm, key=gm.get)
        opex = {}
        for d in ("Dept 1", "Dept 2", "Corporate"):
            rows = dict(rep_sum("Opex", f"entity IN {_leaves(entity, 'Entity')} AND department IN {_leaves(d, 'Department')}"))
            opex[d] = Decimal(str(rows.get(quarter, 0)))
        dept = max(opex, key=opex.get)
        return {"entity": entity, "quarter": quarter, "gross_margin": str(round(gm[(entity, quarter)], 2)),
                "department": dept, "opex": str(round(opex[dept], 2))}
    if task == "p2_top_down_then_adjust":
        rev = _leaves("Revenue", "Account")
        _sql(i, f"""CREATE TEMP TABLE a AS SELECT entity, account, department, replace(time, 'FY2025', 'FY2026') AS time,
            currency, measure, product, value * 30000000 / sum(value) OVER () AS exact FROM finance
            WHERE scenario='Actual' AND time LIKE 'FY2025 %' AND currency='AUD' AND account IN {rev}""")
        _sql(i, LARGEST_REMAINDER.format(out="b", src="(SELECT *, 'all' AS grp, 30000000 AS target FROM a)"))
        grp = (f"CASE WHEN entity IN {_leaves('Entity 1.1', 'Entity')} THEN 'e11' "
               f"WHEN entity IN {_leaves('Entity 1.2', 'Entity')} THEN 'e12' ELSE 'e2' END")
        sums = {g: Decimal(str(v)) for g, v in _sql(i, f"SELECT {grp} AS g, sum(nv) FROM b GROUP BY 1")}
        new12 = (Decimal("21000000") * sums["e12"] / (sums["e12"] + sums["e2"])).quantize(Decimal("0.01"))
        targets = {"e11": Decimal("9000000"), "e12": new12, "e2": Decimal("21000000") - new12}
        values = ", ".join(f"('{g}', {t})" for g, t in targets.items())
        _sql(i, f"""CREATE TEMP TABLE c AS SELECT x.* EXCLUDE (exact, nv, grp, target),
            x.nv * t.target / sum(x.nv) OVER (PARTITION BY x.g) AS exact, x.g AS grp, t.target
            FROM (SELECT *, {grp} AS g FROM b) x JOIN (VALUES {values}) t(g, target) ON t.g = x.g""")
        _sql(i, LARGEST_REMAINDER.format(out="d", src="(SELECT * EXCLUDE (g) FROM c)"))
        _sql(i, f"DELETE FROM finance WHERE scenario='Budget' AND time LIKE 'FY2026 %' AND currency='AUD' AND account IN {rev}")
        _sql(i, """INSERT INTO finance SELECT entity, account, department, time, 'Budget', currency, measure, product, nv
                   FROM d WHERE nv <> 0""")
        r = _sql(i, f"""SELECT sum(value) FROM finance WHERE scenario='Budget' AND currency='AUD' AND account IN {rev}
            AND entity IN {_leaves('Entity 2', 'Entity')} AND time IN ('FY2026 M07', 'FY2026 M08', 'FY2026 M09')""")
        return {"entity_2_q3": str(r[0][0])}
    if task == "p3_compare_versions":
        rev, cogs = _leaves("Revenue", "Account"), _leaves("COGS", "Account")
        target = _ebitda(i, "scenario='Actual' AND time LIKE 'FY2025 %'") * Decimal("1.25")
        grown = lambda g: (f"CASE WHEN scenario='Budget' AND time LIKE 'FY2026 %' AND account IN {rev} THEN round(value * {1 + g}, 2) "
                           f"WHEN scenario='Budget' AND time LIKE 'FY2026 %' AND account IN {cogs} THEN round(value * {1 + g / 2}, 2) "
                           "ELSE value END")
        result = {}
        for g in (Decimal("0.02"), Decimal("0.05"), Decimal("0.08")):
            _sql(i, f"CREATE OR REPLACE TEMP TABLE fin_g AS SELECT * REPLACE ({grown(g)} AS value) FROM finance")
            q = (WEIGHTS + ", " + REPORTING.replace("FROM finance", "FROM fin_g") +
                 "SELECT sum(rep * weight) FROM rep JOIN w USING (account) WHERE scenario='Budget' AND time LIKE 'FY2026 %'")
            result[g] = Decimal(str(_sql(i, q)[0][0]))
        best = min(result, key=lambda g: abs(result[g] - target))
        _sql(i, f"UPDATE finance SET value = {grown(best)}")
        return {"rate": str(best), "ebitda": str(round(result[best], 2))}


def molap_hard(i, task):
    if task == "h1_driver_what_if":
        cur = i.call("search_elements", {"query": H1_ENTITY, "dimension": "Entity"})
        currency = i.api.model.dimensions["Entity"].resolve(H1_ENTITY).attributes["Currency"]  # what describe/search show
        sid = i.call("create_sandbox", {})["sandbox"]
        i.call("write_cells", {"sandbox": sid, "cube": F, "cells": [
            {"cell": {"Entity": H1_ENTITY, "Account": "Headcount", "Department": "Corporate", "Time": f"FY2025 {m}",
                      "Scenario": "Budget", "Currency": currency, "Measure": "Local Amt", "Product": "No Product"}, "value": "5"}
            for m in MONTHS]})
        cell = {"Entity": H1_ENTITY, "Account": "Allocated Overhead", "Time": "FY2025", "Scenario": "Budget",
                "Measure": "Reporting Amt"}
        a, b = (Decimal(c["value"] or 0) for c in i.call("read_cells", {"cube": F, "sandbox": sid, "cells": [
            cell, {**cell, "Department": "Corporate"}]})["cells"])
        i.call("discard_sandbox", {"sandbox": sid})
        assert cur  # (the search is how an agent would find the entity)
        return {"allocated_to_other_departments": str(a - b)}
    if task == "h2_forecast_cut":
        # mode 'scale' multiplies each currency's total by 0.97 (rounded to the cent) and spreads it in its own shape.
        cells = [{"cell": {"Account": "Opex", "Time": "FY2026", "Scenario": "Forecast", "Currency": cur, "Measure": "Local Amt"},
                  "value": "0.97"} for cur in ("AUD", "NZD", "USD", "SGD", "GBP")]
        i.call("write_cells", {"cube": F, "cells": cells, "mode": "scale"})
        return {"done": True}
    if task == "h3_undo_upload":
        sid = i.call("create_sandbox", {"revert_version": 1})["sandbox"]
        i.call("commit_sandbox", {"sandbox": sid})
        return {"done": True}
    if task == "h4_reforecast_from_actuals":
        # One proportional spread of FY2026 Forecast in the shape of FY2025 Actual (shape_from swaps the year).
        actual = {"Entity": "Entity 1.1", "Account": "Revenue", "Scenario": "Actual", "Measure": "Local Amt", "Time": "FY2025"}
        total = Decimal(i.call("read_cells", {"cube": F, "cells": [actual]})["cells"][0]["value"])
        i.call("write_cells", {"cube": F, "spread": "proportional",
                               "shape_from": {"Scenario": "Actual", "Time": "FY2025"},
                               "cells": [{"cell": {**actual, "Scenario": "Forecast", "Time": "FY2026"},
                                          "value": str((total * Decimal("1.04")).quantize(Decimal("0.01")))}]})
        return {"done": True}
    if task == "h5_product_margin":
        return {"margin_pct": _m_read(i, Account="Margin %", Product="Product 1.2", Time="FY2025", Scenario="Actual")}

    if task == "p1_pivot_and_drill":
        regions, quarters = ("Entity 1.1", "Entity 1.2", "Entity 2.1", "Entity 2.2"), [f"FY2025 Q{q}" for q in range(1, 5)]
        base = {"Account": "Gross Margin", "Scenario": "Actual", "Measure": "Reporting Amt"}
        cells = [{**base, "Entity": e, "Time": q} for e in regions for q in quarters]
        got = i.call("read_cells", {"cube": F, "cells": cells})["cells"]
        gm = {(c["Entity"], c["Time"]): Decimal(r["value"]) for c, r in zip(cells, got)}
        entity, quarter = min(gm, key=gm.get)
        depts = ("Dept 1", "Dept 2", "Corporate")
        cells = [{**base, "Account": "Opex", "Entity": entity, "Time": quarter, "Department": d} for d in depts]
        opex = {d: Decimal(r["value"] or 0) for d, r in zip(depts, i.call("read_cells", {"cube": F, "cells": cells})["cells"])}
        dept = max(opex, key=opex.get)
        return {"entity": entity, "quarter": quarter, "gross_margin": str(gm[(entity, quarter)]), "department": dept,
                "opex": str(opex[dept])}
    if task == "p2_top_down_then_adjust":
        aud = {"Account": "Revenue", "Scenario": "Budget", "Time": "FY2026", "Currency": "AUD", "Measure": "Local Amt"}
        i.call("write_cells", {"cube": F, "spread": "proportional", "shape_from": {"Scenario": "Actual", "Time": "FY2025"},
                               "cells": [{"cell": aud, "value": "30000000.00"}]})
        e12, e2 = (Decimal(r["value"]) for r in i.call("read_cells", {"cube": F, "cells": [
            {**aud, "Entity": "Entity 1.2"}, {**aud, "Entity": "Entity 2"}]})["cells"])
        new12 = (Decimal("21000000") * e12 / (e12 + e2)).quantize(Decimal("0.01"))
        i.call("write_cells", {"cube": F, "spread": "proportional", "cells": [
            {"cell": {**aud, "Entity": "Entity 1.1"}, "value": "9000000.00"},
            {"cell": {**aud, "Entity": "Entity 1.2"}, "value": str(new12)},
            {"cell": {**aud, "Entity": "Entity 2"}, "value": str(Decimal("21000000") - new12)}]})
        r = i.call("read_cells", {"cube": F, "cells": [{**aud, "Entity": "Entity 2", "Time": "FY2026 Q3"}]})["cells"][0]
        return {"entity_2_q3": r["value"]}
    if task == "p3_compare_versions":
        target = Decimal(_m_read(i, Account="EBITDA", Time="FY2025", Scenario="Actual")) * Decimal("1.25")
        ebitda, boxes = {}, {}
        for g in ("0.02", "0.05", "0.08"):
            sid = i.call("create_sandbox", {"name": f"growth {g}"})["sandbox"]
            cells = [{"cell": {"Account": a, "Scenario": "Budget", "Time": "FY2026", "Currency": cur, "Measure": "Local Amt"},
                      "value": str(1 + Decimal(g) * k)}
                     for a, k in (("Revenue", 1), ("COGS", Decimal("0.5"))) for cur in ("AUD", "NZD", "USD", "SGD", "GBP")]
            i.call("write_cells", {"sandbox": sid, "cube": F, "cells": cells, "mode": "scale"})
            ebitda[g] = Decimal(i.call("read_cells", {"cube": F, "sandbox": sid, "cells": [
                {"Account": "EBITDA", "Scenario": "Budget", "Time": "FY2026", "Measure": "Reporting Amt"}]})["cells"][0]["value"])
            boxes[g] = sid
        best = min(ebitda, key=lambda g: abs(ebitda[g] - target))
        i.call("commit_sandbox", {"sandbox": boxes[best]})
        return {"rate": best, "ebitda": str(ebitda[best])}


def semantic_hard(i, task):
    leaf = lambda *dims: [{"dimension": d, "level": "leaf"} for d in dims]
    if task == "h1_driver_what_if":
        f = {"Entity": H1_ENTITY, "Time": "FY2025", "Scenario": "Budget"}
        hc = _q(i, ["headcount"], filters=f, group_by=leaf("Time", "Department"), limit=1000)
        pool = {r["Time"]: Decimal(r["shared_services_pool"]) for r in
                _q(i, ["shared_services_pool"], filters=f, group_by=leaf("Time"), limit=100)}
        tot = {}
        for r in hc:
            tot[r["Time"]] = tot.get(r["Time"], 5) + Decimal(r["headcount"])
        out = sum((pool.get(r["Time"], 0) * Decimal(r["headcount"]) / tot[r["Time"]]).quantize(Decimal("0.01"))
                  for r in hc if r["Department"] != "Corporate")
        return {"allocated_to_other_departments": str(out)}
    if task == "h2_forecast_cut":
        rows = _q(i, ["local_amount"], filters={"Account": "Opex", "Time": "FY2026", "Scenario": "Forecast"},
                  group_by=leaf("Entity", "Account", "Department", "Time", "Currency", "Product"), limit=3000)
        writes = []
        for cur in {r["Currency"] for r in rows}:
            mine = [r for r in rows if r["Currency"] == cur]
            target = (sum(Decimal(r["local_amount"]) for r in mine) * Decimal("0.97")).quantize(Decimal("0.01"))
            exact = [(Decimal(r["local_amount"]) * Decimal("0.97"), r) for r in mine]
            floors = [(e.quantize(Decimal("0.01"), rounding="ROUND_FLOOR"), e, r) for e, r in exact]
            left = int((target - sum(v for v, _, _ in floors)) * 100)
            for n, (v, e, r) in enumerate(sorted(floors, key=lambda x: x[1] - x[0], reverse=True)):
                writes.append({**{k.lower(): r[k] for k in ("Entity", "Account", "Department", "Time", "Currency", "Product")},
                               "scenario": "Forecast", "value": str(v + (Decimal("0.01") if n < left else 0))})
        i.call("write_inputs", {"rows": writes})
        return {"done": True}
    if task == "h3_undo_upload":
        return None  # no history: see test_semantic_layer_cannot_undo_exactly
    if task == "h4_reforecast_from_actuals":
        dims = ("Entity", "Account", "Department", "Time", "Currency", "Product")
        old = _q(i, ["local_amount"], filters={"Entity": "Entity 1.1", "Account": "Revenue", "Time": "FY2026",
                                               "Scenario": "Forecast"}, group_by=leaf(*dims), limit=3000)
        act = _q(i, ["local_amount"], filters={"Entity": "Entity 1.1", "Account": "Revenue", "Time": "FY2025",
                                               "Scenario": "Actual"}, group_by=leaf(*dims), limit=3000)
        new = {}
        for r in act:
            key = tuple(r[k] if k != "Time" else r[k].replace("FY2025", "FY2026") for k in dims)
            new[key] = str((Decimal(r["local_amount"]) * Decimal("1.04")).quantize(Decimal("0.01")))
        rows = [{**{k.lower(): v for k, v in zip(dims, key)}, "scenario": "Forecast", "value": val} for key, val in new.items()]
        rows += [{**{k.lower(): r[k] for k in dims}, "scenario": "Forecast", "value": ""} for r in old
                 if tuple(r[k] for k in dims) not in new]
        i.call("write_inputs", {"rows": rows})
        return {"done": True}
    if task.startswith("p"):
        return None  # not scripted through the semantic layer
    if task == "h5_product_margin":
        return {"margin_pct": _q(i, ["margin_pct"], filters={"Product": "Product 1.2", "Time": "FY2025",
                                                             "Scenario": "Actual"})[0]["margin_pct"]}


HARD_SOLUTIONS = {"molap": molap_hard, "sql": sql_hard, "semantic": semantic_hard}


@needs_eval_base
@pytest.mark.parametrize("interface", list(HARD_SOLUTIONS))
@pytest.mark.parametrize("task", HARD)
def test_hard_reference_solutions_pass(tmp_path, interface, task):
    d, i = _run(EVAL_ROOT, tmp_path, interface, task)
    answer = HARD_SOLUTIONS[interface](i, task)
    if answer is None:
        pytest.skip("not solvable, or not scripted, through this interface")
    s = _finish(EVAL_ROOT, d, i, interface, task, answer)
    assert s["pass"], s["problems"]


@needs_eval_base
def test_semantic_layer_cannot_undo_exactly(tmp_path):
    """Without history, dividing the uploaded cells by 1.2 also 'undoes' the colleague's later edit."""
    d, i = _run(EVAL_ROOT, tmp_path, "semantic", "h3_undo_upload")
    dims = ("Entity", "Account", "Department", "Time", "Currency", "Product")
    rows = _q(i, ["local_amount"], filters={"Entity": "Entity 2.1", "Account": "Revenue", "Time": "FY2025 Q4",
                                            "Scenario": "Budget"}, group_by=[{"dimension": x, "level": "leaf"} for x in dims],
              limit=3000)
    i.call("write_inputs", {"rows": [{**{k.lower(): r[k] for k in dims}, "scenario": "Budget",
                                      "value": str((Decimal(r["local_amount"]) / Decimal("1.2")).quantize(Decimal("0.01")))}
                                     for r in rows]})
    s = _finish(EVAL_ROOT, d, i, "semantic", "h3_undo_upload", {"done": True})
    assert not s["pass"] and "1 cells" in s["problems"][0]  # every cell right except the later edit
