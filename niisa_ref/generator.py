# SPDX-License-Identifier: AGPL-3.0-only
"""Synthetic reference finance model and data generator.

Presets:
- tiny:      about 1,500 cells; small enough for the naive evaluator and unit tests.
- standard:  the validation plan's standard model: 8 dimensions, 8-level business hierarchies,
             100M leaf cells by default.
- deep_wide: the validation plan's deep and wide model: 12 dimensions, two ragged hierarchies
             12 levels deep, three alternate reporting hierarchies, 500M leaf cells by default.

All presets share the same finance structure and rules: a P&L with -1 weights, FX translation
to a reporting amount (a rule-driven base cell), an overhead allocation driven by headcount that
reads the translated pool (a rule chain), and margin % computed at every level.

Output is a model directory: model.json, data/Finance.parquet, data/FX.parquet, manifest.json.
Generation is deterministic for a given preset, cell count and seed.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

RULES = [
    "rule alloc_overhead at leaf_only: [Allocated Overhead, Reporting Amt] = "
    "[Shared Services Pool, Department:Corporate] * safe_div([Headcount, Local Amt, Currency:All Currencies], "
    "[Headcount, Local Amt, Currency:All Currencies, Department:All Departments])",
    "rule fx_reporting at leaf_only: [Reporting Amt, Account:FX Translated] = [Local Amt] * FX![Rate]",
    "rule margin_pct at all_levels: [Margin %] = safe_div([Gross Margin, Reporting Amt], [Revenue, Reporting Amt])",
]


@dataclass(frozen=True)
class TreeSpec:
    depth: int  # levels including the root
    fanout: int
    ragged: float = 0.0  # probability that a non-first child stops early as a leaf


@dataclass(frozen=True)
class ExtraDim:
    name: str
    tree: TreeSpec
    alternate: Optional[str] = None  # name of an alternate hierarchy to generate


@dataclass(frozen=True)
class Preset:
    name: str
    cells: int
    years: int
    entity: TreeSpec
    department: TreeSpec
    account: TreeSpec
    scenarios: Tuple[str, ...]
    currencies: Tuple[str, ...]
    extras: Tuple[ExtraDim, ...] = ()
    entity_alternate: bool = False
    department_alternate: bool = False


PRESETS: Dict[str, Preset] = {
    "tiny": Preset(
        name="tiny", cells=1_500, years=1,
        entity=TreeSpec(3, 2), department=TreeSpec(3, 2), account=TreeSpec(4, 2),
        scenarios=("Actual", "Budget"), currencies=("AUD", "NZD", "USD"),
        department_alternate=True,
    ),
    "standard": Preset(
        name="standard", cells=100_000_000, years=2,
        entity=TreeSpec(8, 2), department=TreeSpec(8, 2), account=TreeSpec(8, 2),
        scenarios=("Actual", "Budget", "Forecast"), currencies=("AUD", "NZD", "USD", "SGD", "GBP"),
        extras=(ExtraDim("Product", TreeSpec(8, 3)),),
    ),
    "deep_wide": Preset(
        name="deep_wide", cells=500_000_000, years=2,
        entity=TreeSpec(8, 2), department=TreeSpec(8, 2), account=TreeSpec(8, 2),
        scenarios=("Actual", "Budget", "Forecast"), currencies=("AUD", "NZD", "USD", "SGD", "GBP"),
        extras=(
            ExtraDim("Product", TreeSpec(12, 3, ragged=0.35), alternate="Brand"),
            ExtraDim("Customer", TreeSpec(12, 3, ragged=0.35)),
            ExtraDim("Channel", TreeSpec(3, 3)),
            ExtraDim("Project", TreeSpec(4, 4)),
            ExtraDim("Location", TreeSpec(4, 3)),
        ),
        entity_alternate=True, department_alternate=True,
    ),
}


# ----- hierarchy construction --------------------------------------------------------
def build_tree(root: str, prefix: str, spec: TreeSpec, rng: np.random.Generator,
               base_indent: int = 0) -> Tuple[List[str], List[str]]:
    """Outline lines and leaf names for a generated tree. The first child never stops early,
    so the full depth is always reached."""
    lines = ["  " * base_indent + root]
    leaves: List[str] = []
    if spec.depth <= 1:
        return lines, [root]

    def grow(path: List[int], level: int) -> None:
        for i in range(1, spec.fanout + 1):
            child_path = path + [i]
            name = f"{prefix} {'.'.join(map(str, child_path))}"
            lines.append("  " * (base_indent + level) + name)
            stop = level == spec.depth - 1 or (i > 1 and rng.random() < spec.ragged)
            if stop:
                leaves.append(name)
            else:
                grow(child_path, level + 1)

    grow([], 1)
    return lines, leaves


def _alternate(root: str, group_prefix: str, leaves: List[str], groups: int,
               rng: np.random.Generator) -> List[str]:
    assignment = rng.integers(0, groups, size=len(leaves))
    lines = [root]
    for g in range(groups):
        members = [leaf for leaf, a in zip(leaves, assignment) if a == g]
        if members:
            lines.append(f"  {group_prefix} {g + 1}")
            lines.extend(f"    {m}" for m in members)
    return lines


def build_model(preset: Preset, seed: int) -> Tuple[dict, dict]:
    """The model document and the leaf lists the data generator needs."""
    rng = np.random.default_rng([seed, 1])
    dims = []
    info: dict = {}

    entity_lines, entities = build_tree("Group", "Entity", preset.entity, rng)
    entity_ccy = {e: (preset.currencies[0] if rng.random() < 0.5 else str(rng.choice(preset.currencies)))
                  for e in entities}
    entity_dim = {
        "name": "Entity", "description": "Legal entities rolling up to the group.",
        "hierarchies": {"Legal": entity_lines},
        "elements": {e: {"attributes": {"Currency": c}} for e, c in entity_ccy.items()},
    }
    if preset.entity_alternate:
        entity_dim["hierarchies"]["Management"] = _alternate("Management Total", "Management Region", entities, 6, rng)
    dims.append(entity_dim)
    info["entities"], info["entity_ccy"] = entities, entity_ccy

    # Account: a P&L with sign weights, an FX-translated set, statistics and a ratio.
    sub = TreeSpec(max(preset.account.depth - 2, 1), preset.account.fanout)
    rev_lines, rev = build_tree("Revenue", "Revenue", sub, rng, base_indent=2)
    cogs_lines, cogs = build_tree("COGS", "COGS", sub, rng, base_indent=2)
    opex_lines, opex = build_tree("Opex", "Opex", TreeSpec(max(preset.account.depth - 1, 1), preset.account.fanout), rng, base_indent=1)
    cogs_lines[0] = cogs_lines[0].replace("COGS", "-COGS", 1)
    opex_lines[0] = opex_lines[0].replace("Opex", "-Opex", 1)
    pnl = ["EBITDA", "  Gross Margin"] + rev_lines + cogs_lines + opex_lines + ["    Allocated Overhead"]
    fx_leaves = rev + cogs + opex + ["Shared Services Pool"]
    dims.append({
        "name": "Account", "description": "Chart of accounts. Expenses are stored positive and subtracted by weight.",
        "hierarchies": {
            "P&L": pnl,
            "FX Translated": ["FX Translated"] + [f"  {a}" for a in fx_leaves],
            "Statistics": ["Statistics", "  Headcount"],
        },
        "elements": {
            "Headcount": {"type": "fixed(1)", "unit": "FTE", "description": "Full-time equivalents; the overhead allocation driver."},
            "Margin %": {"type": "float", "unit": "ratio", "description": "Gross margin over revenue, calculated at every level."},
            "Shared Services Pool": {"description": "Shared costs held at the Corporate department before allocation."},
            "Allocated Overhead": {"description": "Shared services cost allocated to departments by headcount."},
        },
    })
    info["accounts"] = {"revenue": rev, "cogs": cogs, "opex": opex}

    dept_lines, depts = build_tree("All Departments", "Dept", preset.department, rng)
    dept_lines.append("  Corporate")
    depts = depts + ["Corporate"]
    dept_dim = {"name": "Department", "description": "Cost centres.", "hierarchies": {"Organisation": dept_lines}}
    if preset.department_alternate:
        dept_dim["hierarchies"]["Function"] = _alternate("All Functions", "Function", depts, 4, rng)
    dims.append(dept_dim)
    info["departments"] = depts

    time_lines, months = ["All Years"], []
    for y in range(preset.years):
        year = f"FY{2025 + y}"
        time_lines.append(f"  {year}")
        for q in range(4):
            time_lines.append(f"    {year} Q{q + 1}")
            for m in range(3):
                month = f"{year} M{q * 3 + m + 1:02d}"
                time_lines.append(f"      {month}")
                months.append(month)
    dims.append({"name": "Time", "description": "Financial years, quarters and months.", "hierarchies": {"Calendar": time_lines}})
    info["months"] = months

    dims.append({"name": "Scenario", "description": "Actual, plan and forecast versions.", "elements": list(preset.scenarios)})
    dims.append({"name": "Currency", "description": "Local currencies; totals are only meaningful for Reporting Amt.",
                 "hierarchies": {"Currencies": ["All Currencies"] + [f"  {c}" for c in preset.currencies]}})
    dims.append({"name": "Measure", "description": "Amounts in local and reporting currency.",
                 "elements": {"Local Amt": {"type": "fixed(2)", "description": "Amount in the entity's local currency."},
                              "Reporting Amt": {"type": "fixed(2)", "description": f"Amount translated to {preset.currencies[0]}."}}})
    dims.append({"name": "FX Measure", "description": "Exchange rate measures.",
                 "elements": {"Rate": {"type": "fixed(6)", "description": f"Units of {preset.currencies[0]} per unit of local currency."}}})

    info["extras"] = []
    for extra in preset.extras:
        lines, leaves = build_tree(f"All {extra.name}s", extra.name, extra.tree, rng)
        lines.append(f"  No {extra.name}")
        dim = {"name": extra.name, "description": f"{extra.name} analysis.", "hierarchies": {"Main": lines}}
        if extra.alternate:
            dim["hierarchies"][extra.alternate] = _alternate(f"All {extra.alternate}s", extra.alternate, leaves, 8, rng)
        dims.append(dim)
        info["extras"].append((extra.name, leaves))

    finance_dims = ["Entity", "Account", "Department", "Time", "Scenario", "Currency", "Measure"] + [e.name for e in preset.extras]
    model = {
        "name": f"reference_finance_{preset.name}",
        "description": "Synthetic finance planning model for the reference evaluator and benchmarks.",
        "dimensions": dims,
        "cubes": [
            {"name": "Finance", "description": "P&L planning cube.", "dimensions": finance_dims,
             "type_dimensions": ["Account", "Measure"], "rules": RULES},
            {"name": "FX", "description": "Monthly exchange rates.", "dimensions": ["Currency", "Time", "FX Measure"],
             "type_dimensions": ["FX Measure"]},
        ],
    }
    return model, info


# ----- data --------------------------------------------------------------------------
def _decimal_array(scaled: np.ndarray, scale: int) -> pa.Array:
    """Exact decimal128 array from scaled int64 values (for example cents)."""
    buf = np.empty((len(scaled), 2), dtype="<i8")
    buf[:, 0] = scaled
    buf[:, 1] = scaled >> 63
    return pa.Array.from_buffers(pa.decimal128(38, scale), len(scaled), [None, pa.py_buffer(buf.tobytes())])


def _dict_column(indices: np.ndarray, names: List[str]) -> pa.DictionaryArray:
    return pa.DictionaryArray.from_arrays(pa.array(indices.astype(np.int32)), pa.array(names, pa.string()))


def _sample_unique(rng: np.random.Generator, radix: List[int], n: int) -> np.ndarray:
    """n distinct combinations from a mixed-radix space, as an (n, len(radix)) index array."""
    space = 1
    for r in radix:
        space *= r
    if space >= 2 ** 63:
        raise ValueError("The sampled space is too large to pack into 64 bits; reduce the leaf counts.")
    n = min(n, space)
    if space <= 20_000_000:
        keys = rng.choice(space, size=n, replace=False)
    else:
        keys = np.empty(0, dtype=np.int64)
        while len(keys) < n:
            extra = rng.integers(0, space, size=int((n - len(keys)) * 1.1) + 16, dtype=np.int64)
            keys = np.unique(np.concatenate([keys, extra]))
        keys = rng.permutation(keys)[:n]
    out = np.empty((n, len(radix)), dtype=np.int64)
    for i in range(len(radix) - 1, -1, -1):
        out[:, i] = keys % radix[i]
        keys = keys // radix[i]
    return out


def generate(preset_name: str, out: "str | Path", cells: Optional[int] = None, seed: int = 7,
             batch_rows: int = 2_000_000, progress: bool = False) -> dict:
    if preset_name not in PRESETS:
        raise ValueError(f"Unknown preset '{preset_name}'. Valid presets: {', '.join(PRESETS)}.")
    preset = PRESETS[preset_name]
    if cells is not None:
        preset = replace(preset, cells=cells)
    started = time.time()
    out = Path(out)
    (out / "data").mkdir(parents=True, exist_ok=True)
    model, info = build_model(preset, seed)
    with open(out / "model.json", "w") as handle:
        json.dump(model, handle, indent=1)

    entities, months, depts = info["entities"], info["months"], info["departments"]
    accounts = info["accounts"]
    pl_accounts = accounts["revenue"] + accounts["cogs"] + accounts["opex"]
    account_names = pl_accounts + ["Headcount", "Shared Services Pool"]
    kind = np.array([0] * len(accounts["revenue"]) + [1] * len(accounts["cogs"]) + [2] * len(accounts["opex"]))
    low = np.array([500_000, 50_000, 10_000])[kind]  # cents
    high = np.array([20_000_000, 6_000_000, 2_000_000])[kind]
    ccy_names = list(preset.currencies)
    ccy_index = np.array([ccy_names.index(info["entity_ccy"][e]) for e in entities])
    extras = info["extras"]
    extra_names = [leaves + [f"No {name}"] for name, leaves in extras]

    dim_names = ["Entity", "Account", "Department", "Time", "Scenario", "Currency", "Measure"] + [n for n, _ in extras]
    vocab = [entities, account_names, depts, months, list(preset.scenarios), ccy_names, ["Local Amt"]] + extra_names
    schema = pa.schema([pa.field(n, pa.dictionary(pa.int32(), pa.string())) for n in dim_names]
                       + [pa.field("value", pa.decimal128(38, 2))])

    blocks = [(e, s, m) for e in range(len(entities)) for s in range(len(preset.scenarios)) for m in range(len(months))]
    if preset.cells < 3 * len(blocks):
        raise ValueError(
            f"Preset '{preset.name}' needs at least {3 * len(blocks):,} cells: {len(blocks):,} entity, scenario and month "
            "blocks, each with at least one P&L cell, one headcount cell and the shared services pool."
        )
    pl_radix = [len(pl_accounts), len(depts)] + [len(leaves) for _, leaves in extras]

    writer = pq.ParquetWriter(out / "data" / "Finance.parquet", schema, compression="zstd")
    pending: List[List[np.ndarray]] = []
    pending_rows = 0
    total_rows = 0

    def flush() -> None:
        nonlocal pending, pending_rows
        if not pending_rows:
            return
        cols = [np.concatenate([p[i] for p in pending]) for i in range(len(dim_names) + 1)]
        arrays = [_dict_column(cols[i], vocab[i]) for i in range(len(dim_names))]
        arrays.append(_decimal_array(cols[-1], 2))
        writer.write_table(pa.Table.from_arrays(arrays, schema=schema))
        pending, pending_rows = [], 0

    no_extra = [len(leaves) for _, leaves in extras]  # index of "No X" in each extra vocabulary
    for b, (e, s, m) in enumerate(blocks):
        rng = np.random.default_rng([seed, 2, b])
        # Each block gets an even share of the requested cells: a quarter (up to one per
        # department) is headcount, one is the shared services pool, and the rest are P&L.
        budget = preset.cells // len(blocks) + (1 if b < preset.cells % len(blocks) else 0)
        n_hc = min(len(depts), max(1, budget // 4))
        combos = _sample_unique(rng, pl_radix, budget - n_hc - 1)
        n = len(combos)
        acct = combos[:, 0]
        cents = rng.integers(low[acct], high[acct])
        hc_depts = np.sort(rng.choice(len(depts), size=n_hc, replace=False))
        hc = rng.integers(10, 500, size=n_hc) * 10  # fixed(1) values stored at scale 2
        rows_acct = np.concatenate([acct, np.full(n_hc, len(pl_accounts)), [len(pl_accounts) + 1]])
        rows_dept = np.concatenate([combos[:, 1], hc_depts, [len(depts) - 1]])  # Corporate is the last department
        pool = rng.integers(2_000, 8_000) * max(n, 1)  # the shared services pool scales with block activity
        values = np.concatenate([cents, hc, [pool]])
        k = len(rows_acct)
        cols = [np.full(k, e), rows_acct, rows_dept, np.full(k, m), np.full(k, s),
                np.full(k, ccy_index[e]), np.zeros(k, dtype=np.int64)]
        for i in range(len(extras)):
            cols.append(np.concatenate([combos[:, 2 + i], np.full(n_hc + 1, no_extra[i])]))
        cols.append(values.astype(np.int64))
        pending.append(cols)
        pending_rows += k
        total_rows += k
        if pending_rows >= batch_rows:
            flush()
            if progress:
                print(f"  {total_rows:,} rows ({100 * (b + 1) / len(blocks):.0f}%)", flush=True)
    flush()
    writer.close()

    # FX rates: a monthly random walk per currency; the reporting currency is 1.
    rng = np.random.default_rng([seed, 3])
    fx_rows = {"Currency": [], "Time": [], "FX Measure": [], "value": []}
    for c, ccy in enumerate(ccy_names):
        rate = 1.0 if c == 0 else float(rng.uniform(0.4, 1.9))
        for month in months:
            if c:
                rate *= float(rng.uniform(0.97, 1.03))
            fx_rows["Currency"].append(ccy)
            fx_rows["Time"].append(month)
            fx_rows["FX Measure"].append("Rate")
            fx_rows["value"].append(int(round(rate * 1_000_000)))
    fx_table = pa.table({
        "Currency": fx_rows["Currency"], "Time": fx_rows["Time"], "FX Measure": fx_rows["FX Measure"],
        "value": _decimal_array(np.array(fx_rows["value"], dtype=np.int64), 6),
    })
    pq.write_table(fx_table, out / "data" / "FX.parquet")

    manifest = {
        "preset": preset.name,
        "seed": seed,
        "requested_cells": preset.cells,
        "finance_input_cells": total_rows,
        "fx_cells": fx_table.num_rows,
        "dimensions": len(dim_names),
        "leaf_counts": {n: len(v) for n, v in zip(dim_names, vocab)},
        "seconds": round(time.time() - started, 2),
    }
    with open(out / "manifest.json", "w") as handle:
        json.dump(manifest, handle, indent=1)
    return manifest
