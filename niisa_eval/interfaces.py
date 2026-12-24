# SPDX-License-Identifier: AGPL-3.0-only
"""The three interfaces an agent can be given for the same model and data.

- molap: the Stage 1 agent API (the thirteen operations), with the same tool schemas as the MCP server.
- sql: DuckDB tables of the input cells, the FX rates, the hierarchies and a change log, a written
  catalog, and one tool that runs any SQL statement. Rules and totals are the agent's job.
- semantic: a metrics layer (named metrics, dimensions with levels, filters, group by) whose
  numbers come from the reference engine, so rules and totals are correct, plus leaf-level
  writes straight to the data. No sandboxes, spreads, history or explanations.

Every base is built from one molap Api, so all three start from identical data and history.
Every interface keeps its state in the run directory, exposes tools() and call(name, args),
and exports the Finance input cells as {(element names...): Decimal} for scoring.
"""

from __future__ import annotations

from . import load_pickle

import json
import pickle
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Mapping, Tuple

import duckdb

from niisa_ref.api import Api
from niisa_ref.errors import NiisaError
from niisa_ref.mcp_server import TOOLS as MOLAP_TOOLS

NameKey = Tuple[str, ...]
CUBE = "Finance"
MAX_GROUPS = 3000


def _jsonable(obj):
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def _tool(name: str, description: str, properties: dict, required=()) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}


SUBMIT = _tool("submit_answer", "Record your final answer for the task as a JSON object with the keys the task asks for. "
               "Calling it again replaces the earlier answer.", {"answer": {"type": "object"}}, ["answer"])


class ToolError(Exception):
    pass


def _names(cube, coord) -> NameKey:
    return tuple(d.elements[e].name for d, e in zip(cube.dims, coord))


def _api_inputs(api: Api) -> Dict[NameKey, Decimal]:
    cube = api.model.cubes[CUBE]
    return {_names(cube, k): api.base.leaf[CUBE][k] for k in api.base.inputs[CUBE]}


def _save_api(api: Api, path: Path) -> None:
    with open(path, "wb") as f:
        pickle.dump(api, f)


# ----- molap ------------------------------------------------------------------------------

class MolapInterface:
    name = "molap"
    state_file = "api.pkl"

    def __init__(self, run_dir: Path) -> None:
        self.path = run_dir / self.state_file
        with open(self.path, "rb") as f:
            self.api: Api = load_pickle(f)

    @classmethod
    def build_base(cls, api: Api, out: Path, notes: Mapping[int, str]) -> None:
        _save_api(api, out / cls.state_file)

    def save(self) -> None:
        _save_api(self.api, self.path)

    def tools(self) -> List[dict]:
        return MOLAP_TOOLS

    def call(self, name: str, args: dict):
        if name not in {t["name"] for t in MOLAP_TOOLS}:
            raise ToolError(f"Unknown tool {name!r}. Tools: {', '.join(t['name'] for t in MOLAP_TOOLS)}.")
        try:
            return getattr(self.api, name)(**args)
        except NiisaError as e:
            raise ToolError(json.dumps(e.to_dict(), default=str))
        except TypeError as e:
            raise ToolError(f"Bad arguments for {name}: {e}")

    def export(self) -> Dict[NameKey, Decimal]:
        return _api_inputs(self.api)


# ----- SQL --------------------------------------------------------------------------------

SQL_CATALOG = """\
# Finance planning database (DuckDB)

## Tables

finance({columns}, value DECIMAL(38,2))
  Input data only: one row per leaf cell that a person entered. Every column except value holds a
  LEAF element name. measure is always 'Local Amt' (amount in the entity's local currency).
  Headcount rows hold FTE in value (one decimal place). Do not store totals or calculated values here;
  they would be double counted. To change the plan, insert, update or delete rows in this table.

fx(currency, time, fx_measure, value DECIMAL(38,6))
  Monthly rates: units of AUD (the reporting currency) per unit of local currency. fx_measure is 'Rate'.

hierarchy(dimension, hierarchy, parent, child, weight INTEGER)
  Parent-child edges for every rollup. A parent's value is the sum of its children times weight.
  weight -1 means the child is subtracted (COGS and Opex are stored positive and subtracted from
  their parents), 0 means it is not added. A leaf can appear in several hierarchies of a dimension.

elements(dimension, element, is_leaf BOOLEAN, type, unit, description, attributes JSON)
  Every element. type is fixed(n) (n decimal places) or float. Entities carry their local Currency
  in attributes.

change_log(version INTEGER, note, {columns}, old_value DECIMAL(38,6), new_value DECIMAL(38,6))
  Every change saved to the plan before today's session, one row per changed finance row. version
  numbers the saves in order; note says what the save was. NULL means the row did not exist. Your own
  changes are not logged.

## Dimensions and hierarchies
{dimensions}

## Business rules (calculated values that are NOT stored in finance)
Reporting Amt is the reporting-currency (AUD) amount. Reports and P&L totals use Reporting Amt.
1. fx_reporting: for the FX-translated accounts ({fx_accounts}), Reporting Amt = Local Amt * fx.value
   for the row's currency and month.
2. alloc_overhead: Allocated Overhead (an Opex account, Reporting Amt only) for each entity, department,
   month, scenario and currency (and the other dimensions of the Shared Services Pool row) = the Shared
   Services Pool's Reporting Amt for that entity, month, scenario and currency in department Corporate
   * (that department's Headcount Local Amt summed over all currencies
      / Headcount Local Amt for the entity summed over all departments and currencies),
   rounded to 2 decimal places (half-even). Shared Services Pool itself is not in the P&L hierarchy;
   Allocated Overhead is how it reaches EBITDA.
3. margin_pct: Margin % = Gross Margin / Revenue (both Reporting Amt), computed at every level from the
   totals (never sum or average the ratios). Empty when Revenue is zero.
Headcount is a statistic, not money, and has no Reporting Amt.

## Conventions
- An element name in a question can be a total (e.g. EBITDA, FY2025, Group, All Departments);
  resolve it to its leaves through hierarchy, applying weights along the path.
- Missing rows mean zero.
- The sql tool runs one statement (SELECT, INSERT, UPDATE, DELETE, CREATE TEMP TABLE/VIEW, ...).
  Results show at most 200 rows.
"""


class SqlInterface:
    name = "sql"
    state_file = "db.duckdb"
    catalog_file = "catalog.md"

    def __init__(self, run_dir: Path) -> None:
        self.run_dir = run_dir
        self.con = duckdb.connect(str(run_dir / self.state_file))
        self.columns = [r[1] for r in self.con.execute("PRAGMA table_info('finance')").fetchall()][:-1]

    @classmethod
    def build_base(cls, api: Api, out: Path, notes: Mapping[int, str]) -> None:
        model, cube = api.model, api.model.cubes[CUBE]
        cols = [d.name.lower() for d in cube.dims]
        coldefs = ", ".join(f"{c} VARCHAR" for c in cols)
        marks = ",".join("?" * (len(cols) + 1))
        con = duckdb.connect(str(out / cls.state_file))
        con.execute(f"CREATE TABLE finance({coldefs}, value DECIMAL(38,2))")
        con.executemany(f"INSERT INTO finance VALUES ({marks})", [k + (v,) for k, v in _api_inputs(api).items()])
        fx = model.cubes["FX"]
        con.execute("CREATE TABLE fx(currency VARCHAR, time VARCHAR, fx_measure VARCHAR, value DECIMAL(38,6))")
        con.executemany("INSERT INTO fx VALUES (?,?,?,?)",
                        [_names(fx, k) + (api.base.leaf["FX"][k],) for k in api.base.inputs["FX"]])
        con.execute("CREATE TABLE hierarchy(dimension VARCHAR, hierarchy VARCHAR, parent VARCHAR, child VARCHAR, weight INTEGER)")
        con.execute("CREATE TABLE elements(dimension VARCHAR, element VARCHAR, is_leaf BOOLEAN, type VARCHAR, unit VARCHAR, "
                    "description VARCHAR, attributes JSON)")
        elements, edges, dims_text = [], [], []
        for dim in model.dimensions.values():
            for el in dim.elements:
                elements.append([dim.name, el.name, el.is_leaf, str(el.numeric_type) if el.numeric_type else None, el.unit,
                                 el.description or None, json.dumps(el.attributes) if el.attributes else None])
                edges.extend([dim.name, el.hierarchy, el.name, dim.elements[c].name, w] for c, w in el.children)
            hier = ", ".join(f"{h} (top: {dim.elements[r].name})" for h, r in dim.hierarchies.items()) or "none (flat list)"
            dims_text.append(f"- {dim.name}: {dim.description} Hierarchies: {hier}. {len(dim.leaf_ids)} leaves, "
                             f"{len(dim.elements)} elements, {dim.depth()} levels.")
        con.executemany("INSERT INTO elements VALUES (?,?,?,?,?,?,?)", elements)
        con.executemany("INSERT INTO hierarchy VALUES (?,?,?,?,?)", edges)
        con.execute(f"CREATE TABLE change_log(version INTEGER, note VARCHAR, {coldefs}, old_value DECIMAL(38,6), "
                    "new_value DECIMAL(38,6))")
        log = [[h["version"], notes.get(h["version"], "")] + list(_names(cube, coord)) + [h["old"], h["new"]]
               for (cname, coord), hist in api.history.items() if cname == CUBE for h in hist]
        if log:
            con.executemany(f"INSERT INTO change_log VALUES ({','.join('?' * (len(cols) + 4))})", log)
        con.close()
        acct = model.dimensions["Account"]
        fx_accounts = acct.leaves_under(acct.resolve("FX Translated").id)
        names = [acct.elements[e].name for e in fx_accounts]
        fx_text = ", ".join(names) if len(names) <= 12 else (
            f"every leaf under 'FX Translated' in the Account hierarchy table, {len(names)} accounts")
        (out / cls.catalog_file).write_text(SQL_CATALOG.format(columns=", ".join(cols), dimensions="\n".join(dims_text),
                                                               fx_accounts=fx_text))

    def save(self) -> None:
        self.con.close()

    def tools(self) -> List[dict]:
        return [
            _tool("describe_database", "The database catalog: tables, hierarchies, the business rules for calculated "
                  "values, and conventions. Read this first.", {}),
            _tool("sql", "Run one SQL statement (DuckDB dialect) against the finance database. Returns columns and up to "
                  "200 rows, or the number of rows changed.", {"query": {"type": "string"}}, ["query"]),
        ]

    def call(self, name: str, args: dict):
        if name == "describe_database":
            return (self.run_dir / self.catalog_file).read_text()
        if name == "sql":
            query = args.get("query")
            if not isinstance(query, str) or not query.strip():
                raise ToolError("sql needs a 'query' string.")
            try:
                rel = self.con.execute(query)
                if rel.description is None:
                    return {"ok": True}
                cols = [d[0] for d in rel.description]
                rows = rel.fetchmany(201)
                out = {"columns": cols, "rows": [[_jsonable(v) for v in r] for r in rows[:200]]}
                if len(rows) > 200:
                    out["truncated"] = "More than 200 rows; add a filter, aggregate or LIMIT."
                return out
            except duckdb.Error as e:
                raise ToolError(f"{type(e).__name__}: {e}")
        raise ToolError(f"Unknown tool {name!r}. Tools: describe_database, sql.")

    def export(self) -> Dict[NameKey, Decimal]:
        out: Dict[NameKey, Decimal] = {}
        for row in self.con.execute(f"SELECT {', '.join(self.columns)}, value FROM finance").fetchall():
            key = tuple(str(x) for x in row[:-1])
            out[key] = out.get(key, Decimal(0)) + Decimal(row[-1] if row[-1] is not None else 0)
        return out


# ----- semantic layer ---------------------------------------------------------------------

# metric name -> (Account element or None if the account comes from filters/group_by, Measure, description)
METRICS = {
    "revenue": ("Revenue", "Reporting Amt", "Total revenue, AUD."),
    "cogs": ("COGS", "Reporting Amt", "Cost of goods sold, AUD, shown positive."),
    "gross_margin": ("Gross Margin", "Reporting Amt", "Revenue minus COGS, AUD."),
    "opex": ("Opex", "Reporting Amt", "Operating expenses including Allocated Overhead, AUD, shown positive."),
    "allocated_overhead": ("Allocated Overhead", "Reporting Amt",
                           "Shared services cost allocated to departments by headcount share, AUD (calculated)."),
    "ebitda": ("EBITDA", "Reporting Amt", "Gross margin minus opex, AUD."),
    "margin_pct": ("Margin %", "Reporting Amt", "Gross margin / revenue as a ratio, correct at every level (calculated)."),
    "shared_services_pool": ("Shared Services Pool", "Reporting Amt",
                             "Shared costs held in department Corporate before allocation, AUD."),
    "headcount": ("Headcount", "Local Amt", "Full-time equivalents (FTE)."),
    "amount": (None, "Reporting Amt", "Any account's amount in AUD; give the account in filters or group_by."),
    "local_amount": (None, "Local Amt", "Any account's amount in local currency (the stored input); give the account "
                                        "in filters or group_by. Mixes currencies unless you filter or group by Currency."),
}
MEMBERS_SHOWN = 25


class SemanticInterface:
    name = "semantic"
    state_file = "semantic.pkl"

    def __init__(self, run_dir: Path) -> None:
        self.path = run_dir / self.state_file
        with open(self.path, "rb") as f:
            self.api: Api = load_pickle(f)
        self.cube = self.api.model.cubes[CUBE]
        self.dims = [d.name for d in self.cube.dims if d.name != "Measure"]

    @classmethod
    def build_base(cls, api: Api, out: Path, notes: Mapping[int, str]) -> None:
        _save_api(api, out / cls.state_file)

    def save(self) -> None:
        _save_api(self.api, self.path)

    # Levels come from the dimension's first hierarchy, by depth. A leaf that ends above a level is
    # carried down into it, so every level covers the whole hierarchy (ragged hierarchies).
    def _level_map(self, dim) -> Dict[str, Dict[int, int]]:
        """level name -> {leaf id: id of the member at that level}."""
        out: Dict[str, Dict[int, int]] = {"leaf": {e: e for e in dim.leaf_ids}}
        if not dim.hierarchies:
            return out
        root = next(iter(dim.hierarchies.values()))
        depth = dim.depth()
        for level in range(depth):
            mapping: Dict[int, int] = {}

            def walk(eid: int, d: int, member: int) -> None:
                member = eid if d <= level else member
                kids = dim.elements[eid].children
                if not kids:
                    mapping[eid] = member
                for c, _ in kids:
                    walk(c, d + 1, member)

            walk(root, 0, root)
            out[f"level_{level}"] = mapping
        return out

    def tools(self) -> List[dict]:
        dims = ", ".join(d.lower() for d in self.dims)
        return [
            _tool("describe_semantic_layer", "List the metrics, the dimensions with their levels and members, and how to "
                  "query and write. Read this first.", {}),
            _tool("query", "Query metrics, optionally grouped by dimension levels. Returns one row per group with data, "
                  f"up to {MAX_GROUPS} groups.",
                  {"metrics": {"type": "array", "items": {"type": "string"}},
                   "group_by": {"type": "array", "items": {"type": "object", "properties": {
                       "dimension": {"type": "string"}, "level": {"type": "string", "description": "e.g. level_1, leaf"}},
                       "required": ["dimension", "level"]},
                       "description": "Group by the members of these levels (within the filters)."},
                   "filters": {"type": "object", "additionalProperties": {"type": "string"},
                               "description": "{dimension: one element, a leaf or a total}. Unfiltered dimensions use "
                                              "their total (Scenario defaults to Actual)."},
                   "order_by": {"type": "string", "description": "A metric name; prefix with - for descending."},
                   "limit": {"type": "integer", "default": 100}},
                  ["metrics"]),
            _tool("write_inputs", "Insert, change or delete stored input rows (amounts in local currency, or Headcount in "
                  f"FTE). Every row names a leaf element for each of: {dims}. value \"\" or \"0\" deletes the row. Totals "
                  "and calculated metrics cannot be written. Up to 1000 rows per call; the change is saved immediately.",
                  {"rows": {"type": "array", "items": {"type": "object", "properties": {
                      **{d.lower(): {"type": "string"} for d in self.dims}, "value": {"type": "string"}}}}},
                  ["rows"]),
        ]

    def _describe(self) -> dict:
        dims = {}
        for name in self.dims:
            dim = self.api.model.dimensions[name]
            levels = {}
            for level, mapping in self._level_map(dim).items():
                members = sorted(set(mapping.values()), key=lambda e: e)
                shown = [dim.elements[e].name for e in members[:MEMBERS_SHOWN]]
                levels[level] = shown if len(members) <= MEMBERS_SHOWN else {
                    "count": len(members), "first": shown, "note": "Filter on a parent to list the members under it."}
            dims[name] = {"description": dim.description, "levels": levels}
            other = [dim.elements[r].name for r in list(dim.hierarchies.values())[1:]]
            if other:
                dims[name]["other_totals"] = other
        return {
            "metrics": {k: v[2] for k, v in METRICS.items()},
            "dimensions": dims,
            "notes": [
                "Expense metrics (cogs, opex, allocated_overhead) are positive; ebitda subtracts them.",
                "Reporting-currency metrics include calculated values (currency translation and the overhead "
                "allocation); stored inputs are Local Amt per leaf cell and Headcount.",
                "Scenario has no total: filter it or group by it. It defaults to Actual.",
                "Writes change the stored inputs immediately; there is no undo, history or draft area.",
            ],
        }

    def _cell(self, metric: str, filt: Dict[str, str]) -> dict:
        account, measure, _ = METRICS[metric]
        cell = dict(filt)
        if account is not None:
            if "Account" in filt:
                raise ToolError(f"Metric {metric!r} fixes the account; don't filter or group by Account with it. "
                                "Use 'amount' or 'local_amount' for a chosen account.")
            cell["Account"] = account
        elif "Account" not in filt:
            raise ToolError(f"Metric {metric!r} needs an Account in filters or group_by.")
        cell["Measure"] = measure
        cell.setdefault("Scenario", "Actual")
        return cell

    def _dim_name(self, d: str) -> str:
        for name in self.dims:
            if name.lower() == str(d).strip().lower():
                return name
        raise ToolError(f"Unknown dimension {d!r}. Dimensions: {', '.join(self.dims)}.")

    def _query(self, args: dict) -> dict:
        metrics = args.get("metrics") or []
        unknown = [m for m in metrics if m not in METRICS]
        if not metrics or unknown:
            raise ToolError(f"Unknown or missing metrics {unknown}. Metrics: {', '.join(METRICS)}.")
        model = self.api.model
        filters = {}
        for d, e in (args.get("filters") or {}).items():
            dname = self._dim_name(d)
            try:
                filters[dname] = model.dimensions[dname].resolve(e).name
            except NiisaError as err:
                raise ToolError(err.render())
        groups = []
        for g in args.get("group_by") or []:
            dname = self._dim_name(g.get("dimension", ""))
            maps = self._level_map(model.dimensions[dname])
            if g.get("level") not in maps:
                raise ToolError(f"Unknown level {g.get('level')!r} for {dname}. Levels: {', '.join(maps)}.")
            groups.append((dname, maps[g["level"]]))
        # Like GROUP BY: the groups are those holding data (inputs or calculated leaves) within the filters.
        pos = {d.name: i for i, d in enumerate(self.cube.dims)}
        scope = dict(filters)
        if "Scenario" not in scope and "Scenario" not in [d for d, _ in groups]:
            scope["Scenario"] = "Actual"
        allowed = {pos[d]: frozenset(model.dimensions[d].leaves_under(model.dimensions[d].resolve(e).id))
                   for d, e in scope.items()}
        combos = set()
        if groups:
            for coord in self.api.base.leaf[CUBE]:
                if all(coord[p] in s for p, s in allowed.items()):
                    combo = tuple(m.get(coord[pos[d]]) for d, m in groups)
                    if None not in combo:
                        combos.add(combo)
                        if len(combos) > MAX_GROUPS:
                            raise ToolError(f"More than {MAX_GROUPS} groups; filter further or group at a higher level.")
        combos = sorted(combos) if groups else [()]
        if len(combos) * len(metrics) > MAX_GROUPS * 2:
            raise ToolError("Too many cells; query fewer metrics or groups at once.")
        cells, keys = [], []
        for combo in combos:
            f = dict(filters)
            f.update({d: model.dimensions[d].elements[m].name for (d, _), m in zip(groups, combo)})
            for metric in metrics:
                cells.append(self._cell(metric, f))
                keys.append((combo, metric))
        values = {}
        for i in range(0, len(cells), 500):
            res = self.api.read_cells(CUBE, cells[i:i + 500])
            for key, c in zip(keys[i:i + 500], res["cells"]):
                values[key] = c["value"]
        rows = []
        for combo in combos:
            vals = {m: values[(combo, m)] for m in metrics}
            if all(v is None for v in vals.values()):
                continue
            rows.append({**{d: model.dimensions[d].elements[m].name for (d, _), m in zip(groups, combo)}, **vals})
        order = args.get("order_by")
        if order:
            desc = order.startswith("-")
            key = order.lstrip("-")
            if key not in metrics:
                raise ToolError("order_by must name one of the queried metrics.")
            rows.sort(key=lambda r: Decimal(str(r[key])) if r[key] is not None else Decimal("-Infinity"), reverse=desc)
        limit = int(args.get("limit") or 100)
        return {"filters": filters, "rows": _jsonable(rows[:limit]), **({"truncated": len(rows)} if len(rows) > limit else {})}

    def _write(self, args: dict) -> dict:
        rows = args.get("rows") or []
        if not rows or len(rows) > 1000:
            raise ToolError("write_inputs takes 1 to 1000 rows.")
        cells = []
        for r in rows:
            cell = {self._dim_name(k): v for k, v in r.items() if k.lower() != "value"}
            missing = [d for d in self.dims if d not in cell]
            if missing:
                raise ToolError(f"Each row needs {', '.join(d.lower() for d in self.dims)} and value; missing {missing}.")
            for d in self.dims:
                dim = self.api.model.dimensions[d]
                if not dim.is_leaf(dim.resolve(cell[d]).id):
                    raise ToolError(f"'{cell[d]}' in {d} is a total. Write leaf rows only; this layer does not allocate "
                                    "totals to leaves.")
            cell["Measure"] = "Local Amt"
            value = r.get("value", r.get("Value"))
            cells.append({"cell": cell, "value": "" if value is None else value})
        self.api.write_cells(None, CUBE, cells)  # checked as a batch, then committed at once
        return {"ok": True, "rows_written": len(cells)}

    def call(self, name: str, args: dict):
        try:
            if name == "describe_semantic_layer":
                return self._describe()
            if name == "query":
                return self._query(args)
            if name == "write_inputs":
                return self._write(args)
        except NiisaError as e:
            raise ToolError(e.render())
        raise ToolError(f"Unknown tool {name!r}. Tools: describe_semantic_layer, query, write_inputs.")

    def export(self) -> Dict[NameKey, Decimal]:
        return _api_inputs(self.api)


INTERFACES = {"molap": MolapInterface, "sql": SqlInterface, "semantic": SemanticInterface}


def build_bases(api: Api, out: Path, notes: Mapping[int, str] = None) -> None:
    """Build every interface's starting state from one Api (data and committed history)."""
    out.mkdir(parents=True, exist_ok=True)
    for cls in INTERFACES.values():
        cls.build_base(api, out, notes or {})
