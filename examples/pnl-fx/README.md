# P&L budget with FX

A group P&L for FY2027 with three entities that plan in their own currency (AUD, GBP, USD) and report in AUD. An agent built this model in an agent setup trial, using only the docs.

## Run it

```bash
niisa compile examples/pnl-fx          # writes examples/pnl-fx/engine
niisa serve examples/pnl-fx/engine     # MCP server on stdio
```

To connect an agent, add the server to its MCP configuration (see the README). Commits are saved in `examples/pnl-fx/engine`. Once it holds commits, `niisa compile` refuses to overwrite it unless you pass `--discard-commits`, which deletes them.

## What is in it

- **`model.json`** declares:
  - **Dimensions:** Entity (with Currency and Country attributes), Account, Time (FY2027 by quarter and month, July to June), Version, Currency and Measure. FX Measure is used by the FX cube.
  - **Cubes:** PnL and FX.
- **`data/FX.csv`** holds the monthly Budget rates to AUD. It has one column per dimension of the FX cube, plus `value`.

Each entity enters its numbers in **PnL** at `Measure: Local Amt`, under its own currency (UK Ltd under GBP, for example). The rule `[AUD Amt] = [Local Amt] * FX![Rate]` translates every input at that month's rate. Read group totals at `Measure: AUD Amt`, `Currency: All Currencies`.

Costs are stored as positive numbers. The `-` in the Account outline subtracts them from their parent, so EBIT comes out right.

Today nothing stops an entity writing under another entity's currency. Only AUD Amt totals mean anything: Local Amt totals across currencies, and rates summed over months, are not meaningful. Both are planned (see `docs/roadmap.md`).

## Try

These are MCP tool calls. Arguments are shown as JSON.

1. Enter UK rent for the year, spread evenly over the months. Without a `sandbox` the write commits straight to the base:

   ```json
   write_cells {"cube": "PnL", "spread": "equal",
     "cells": [{"cell": {"Entity": "UK Ltd", "Account": "Rent", "Time": "FY2027",
                         "Version": "Budget", "Currency": "GBP", "Measure": "Local Amt"},
                "value": "120000"}]}
   ```

2. Read the group's Q1 rent in AUD. It is 58,530.00, the GBP 10,000 a month at the July to September rates:

   ```json
   read_cells {"cube": "PnL", "cells": [{"Entity": "Group", "Account": "Rent", "Time": "FY2027 Q1",
     "Version": "Budget", "Currency": "All Currencies", "Measure": "AUD Amt"}]}
   ```

3. Call `explain_cell` on one month's AUD Amt to see the rule, its description and both inputs, and the rule in plain words with their values (`formula`).
