# Reference foundation

The reference foundation is the slow, obviously correct version of the engine, plus the model format and data the fast engine will be tested on. It is written in Python and lives in `niisa_ref/`.

It has three jobs:

- **Correctness oracle.** The Rust engine is checked against it by differential testing, as the design doc requires.
- **Stage 1 backend.** The interface-first agent evaluation uses it through an MCP server with the thirteen operations (see Agent API and MCP server).
- **Benchmark data.** The generator produces the validation plan's standard and deep and wide models at any size.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest

# Generate models (output goes in generated/, which git ignores)
.venv/bin/python -m niisa_ref generate --preset tiny --out generated/tiny
.venv/bin/python -m niisa_ref generate --preset deep_wide --cells 10000000 --out generated/deep_wide_10m

# Inspect and query (the evaluator is for small models only)
.venv/bin/python -m niisa_ref describe generated/tiny
.venv/bin/python -m niisa_ref validate generated/tiny
.venv/bin/python -m niisa_ref read generated/tiny Entity=Group Account=EBITDA "Department=All Departments" \
    Time=FY2025 Scenario=Actual "Currency=All Currencies" "Measure=Reporting Amt" --explain
```

## Layout

| Module | Purpose |
| --- | --- |
| `model.py` | Dimensions, hierarchies, elements, numeric types and cubes, loaded from JSON |
| `rules.py` | Rule parser, name resolution and definition-time checks, including cycle detection |
| `evaluator.py` | The naive reference evaluator, with `read`, `leaf_cells` and `explain` |
| `data.py` | Loading cube data from Parquet or CSV, with input checks |
| `generator.py` | Synthetic reference finance model and data, in three presets |
| `incremental.py` | Incremental engine prototype: stored totals, materialised rule cells and cached ratios, kept correct across writes |
| `errors.py` | Errors that state the problem, the valid options and a suggested fix |
| `api.py` | The thirteen agent operations, with sandboxes and spreading, over the incremental engine |
| `mcp_server.py` | MCP server on stdio exposing `api.py` as tools (`python -m niisa_ref serve DIR`) |
| `niisa_eval/` | Stage 1 agent evaluation: tasks, three interfaces (molap, SQL, semantic layer), scoring and the `scripts/ev` CLI |

## Model format

A model directory holds `model.json` and `data/<Cube>.parquet` (or `.csv`). Each data file has one column per dimension, holding element names, and a `value` column.

```json
{
  "name": "example",
  "dimensions": [
    {
      "name": "Account",
      "hierarchies": {
        "P&L": ["EBITDA", "  Gross Margin", "    Revenue", "    -COGS", "  -Opex"],
        "Statistics": ["Statistics", "  Headcount"]
      },
      "elements": {
        "Headcount": {"type": "fixed(1)", "unit": "FTE", "aliases": ["FTE"]},
        "Margin %": {"type": "float"}
      }
    },
    {"name": "Scenario", "elements": ["Actual", "Budget"]}
  ],
  "cubes": [
    {"name": "Finance", "dimensions": ["Account", "Scenario"],
     "type_dimensions": ["Account"], "rules": ["rule margin_pct at all_levels: ..."]}
  ]
}
```

**Hierarchies** are indented outlines, two spaces per level. A `-` prefix gives the element weight -1 under its parent and `~` gives weight 0; the default is +1. A dimension can have several hierarchies. Leaves can be shared between hierarchies, but a consolidated element belongs to exactly one, and an element has at most one parent per hierarchy. There is no depth limit, and hierarchies can be ragged.

**Elements** not placed in any hierarchy are standalone leaves. Element metadata can set a description, unit, aliases, attributes and a numeric type.

**Numeric types** are `fixed(n)` (decimal with n places, the default being `fixed(2)`) or `float`. A cell's type comes from the first of the cube's `type_dimensions` whose element declares a type. A float element cannot sit under a consolidation with a non-zero weight, because ratios cannot be summed.

**Names** are matched case-insensitively with whitespace collapsed, and aliases resolve like names. A miss returns the closest matches. Names starting `#_` are reserved for what niisa generates: a model cannot declare a dimension, cube or subset with one. A dimension's attributes are the generated cube `#_<Dimension>` over the dimension and `#_<Dimension>_`; the prefix reads the same in every language and cannot clash with a name a person chose.

**Subsets** (milestone 7c) are named queries over one dimension, declared under the dimension's `"subsets"` and evaluated when used, so they follow structure, attribute and data changes (a sandbox sees its own). The stages apply in this order, each optional: `hierarchy` (`{"below": E}` in outline order or `{"above": E}` nearest first, `depth` counted along the shortest path, `leaves` or `totals`, `level` counted from the leaves, `hierarchy` to stay in one), `text` (`{"regex": ..., "on": "name" | <alias or text attribute>}`, case-insensitive, a match anywhere; a list is alternatives), `where` (as read_slice's), `data` (`{"cube", "cell", "top": N | "above": X | "below": X}`; the cell fixes the other dimensions, empty and text cells never count, top is largest first), `picklist` (`{"elements", "mode": "only" | "add_front" | "add_end"}`; only keeps the listed order, so a picklist alone is a static list) and `sort` (`by` definition, name, attribute or value, `descending`; empty values last, ties keep their order). Every dimension also has the standard subsets `#_All`, `#_Leaves`, `#_Totals`, `#_<root> tree`, `#_Level n` and `#_Default`; the prefix `#_` is reserved for names niisa generates, so a model can call its own subset `All`. Regular expressions use the syntax both engines share (`niisa_ref/subsets.py`, `regex_to_python`): the Rust regex crate's, less what Python cannot run, with lookaround, backreferences, Unicode classes, possessive and atomic forms, unescaped `]`, `}` or `{`, nested classes and the flags other than `i`, `m` and `s` refused by name when the model loads.

## Rule language

```text
rule <name> at leaf_only|all_levels: <target> = <expression>
```

- **Target.** A reference in this cube, such as `[Reporting Amt, Account:FX Translated]`. A consolidated element in a target means every leaf under it for `leaf_only` rules, and the element and everything under it for `all_levels` rules.
- **References.** `[a, Dim:b]` reads the cell at the current coordinate with the named elements substituted. An unqualified name must belong to exactly one dimension of the cube. `Cube![...]` reads another cube: dimensions shared with this cube follow the current coordinate, and the others must be pinned unless they have only one element.
- **Expressions.** Numbers, references, `+`, `-`, `*`, parentheses, and the functions `safe_div(a, b)`, `min(...)`, `max(...)` and `abs(a)`. Plain `/` is rejected in favour of `safe_div`, which returns empty for a zero or empty denominator.
- **Precedence.** A cell takes its value from the first rule, in the order listed, whose target matches it.

**Definition-time checks** reject unknown elements (with the closest matches), ambiguous names (with the qualified options), unknown functions and levels, wrong argument counts, plain division, duplicate rule names, cross-cube references with unpinned dimensions, and cycles. A cycle is reported with the rules involved, for example `a -> b -> a`. The cycle check is conservative and works on regions, so it can reject a rule pair that would not actually loop; narrowing the target or references resolves that.

## Evaluation semantics

- **Zero and empty are the same.** Arithmetic treats empty as 0, and a result of 0 is empty.
- **Three calculation paths,** as in the design doc. Input leaf cells read their stored value. Rule-driven base cells (`leaf_only`) are computed from their inputs and consolidate like any other leaf. Consolidated-level rules (`all_levels`) are computed from already-consolidated inputs, so a ratio at a total is never a sum of ratios.
- **Consolidation** is the sum of leaf descendants multiplied by the product of the weights along each path, across every dimension.
- **Float cells never consolidate.** Their totals exist only if an `all_levels` rule defines them.
- **Rounding.** Fixed-point results are rounded half-even to the cell's scale when a rule result or a total is produced. Totals are exact and independent of summation order.
- **Which rule cells exist.** A leaf cell a rule calculates exists where the rule's condition holds, and is empty elsewhere whatever the expression would give there. The condition comes from the expression's same-cube references: a product needs every factor to be non-empty, a sum, `min` or `max` needs any term, `safe_div` needs its numerator, and negation and `abs` keep their operand's. Constants and cross-cube references neither drive a cell nor stop one, so `[Local Amt] - 1` exists where Local Amt is non-empty (499.00 beside 500.00, and empty, not -1.00, beside an empty Local Amt), `[Local Amt] * FX![Rate]` where Local Amt is, and `([Local Amt] - 1) * [Headcount]` where both are. A rule whose expression has no same-cube reference, such as a constant or a cross-cube reference alone, calculates no leaf cells. Direct reads, `explain_cell` and the totals above all see the same cells, so a total is always the sum of the leaves that exist. To find the cells, the evaluator reduces the expression to driver references (the cheaper side of a product, every side of a sum that has references, the numerator of `safe_div`) and maps each populated cell a driver can read back to target cells. Rules are processed in dependency order, so a chain (local amount, then reporting amount, then allocation) sees the cells of the rules it reads.

## Input checks

Loading rejects, with a model-friendly error: unknown element names (with the closest matches), values on consolidated elements, values on cells a rule calculates, values with more decimals than the cell type allows, duplicate coordinates and missing columns.

## The reference finance model

Every generated preset shares one finance structure:

- **Finance cube:** Entity, Account, Department, Time, Scenario, Currency, Measure, plus extra analysis dimensions in the larger presets.
- **FX cube:** Currency, Time and FX Measure (`Rate`, `fixed(6)`).
- **Account** has a P&L hierarchy with -1 weights for COGS and Opex, an `FX Translated` hierarchy listing the accounts that hold local-currency data, a `Statistics` hierarchy for Headcount (`fixed(1)`), and a standalone `Margin %` (`float`).

The three rules form a chain:

```text
rule alloc_overhead at leaf_only: [Allocated Overhead, Reporting Amt] =
    [Shared Services Pool, Department:Corporate] *
    safe_div([Headcount, Local Amt, Currency:All Currencies],
             [Headcount, Local Amt, Currency:All Currencies, Department:All Departments])
rule fx_reporting at leaf_only: [Reporting Amt, Account:FX Translated] = [Local Amt] * FX![Rate]
rule margin_pct  at all_levels: [Margin %] = safe_div([Gross Margin, Reporting Amt], [Revenue, Reporting Amt])
```

FX translation produces rule-driven base cells. The allocation reads the translated pool, so it depends on the FX rule, and its results feed EBITDA through Opex. Margin % is computed from totals at every level.

## Presets

| Preset | Dimensions | Business hierarchies | Default input cells | Intended use |
| --- | --- | --- | --- | --- |
| `tiny` | 7 | 3 to 4 levels | 1,500 | Unit tests and examples |
| `standard` | 8 | 8 levels (Entity, Account, Department, Product) | 100M | Validation plan standard model |
| `deep_wide` | 12 | Two ragged 12-level hierarchies (Product, Customer), 8 levels elsewhere, three alternate hierarchies (Entity, Department, Product) | 500M | Validation plan deep and wide model |

Time is four levels (all years, year, quarter, month) and Scenario, Currency and Measure are shallow in every preset, as they are in real models. "8-level" and "12-level" refer to the business dimensions.

Generation is deterministic for a given preset, cell count and seed. Data is spread evenly over entity, scenario and month blocks. In each block, a quarter of the cells (up to one per department) is headcount, one is the shared services pool, and the rest are P&L cells at random account, department and analysis combinations. Element names are dictionary-encoded in Parquet, and values are exact `decimal(38, 2)`.

`--cells` sets the input cell count. A preset needs at least three cells per block, and the generator says so if the request is smaller. The tiny preset's model space holds about 3,800 P&L cells, so larger requests are capped; the manifest always reports the actual count.

## Incremental engine and invalidation testing

Keeping stored and cached values correct as cells change is the hardest part of the engine to get right, so it is prototyped and attacked with tests before any Rust is written.

**Two implementations, one answer.** `Evaluator.write` recomputes everything from scratch after every write. It is slow, has nothing to invalidate, and is the answer key. `IncrementalEngine` (`incremental.py`) implements the design doc's maintenance logic:

- **Leaf store.** Inputs and rule-driven base cells. Rule-driven cells are materialised and recomputed only when an input they read changes.
- **Stored totals.** Computed on first read as exact sums, then updated only by deltas pushed up from changed leaves.
- **Cached ratios.** `all_levels` rule results at totals record the chunks they read and when. A read recomputes one only if a chunk in its footprint changed since. Chunk dimensions are configurable per cube.
- **Rule cells.** For each rule, the leaf cells it may make non-empty. A cell joins when one of the rule's driver inputs becomes non-empty and leaves when all of them are empty.
- **Propagation.** A write finds every rule cell that reads the changed cell: directly, through a total containing it, or from another cube. Those cells are recomputed in global rule-dependency order, and each one that changes is propagated the same way.

The engine is also built by replaying its input data as writes, so every test exercises the write path.

**Tests.**

| File | What it does |
| --- | --- |
| `tests/test_incremental.py` | One test per known hazard, with hand-worked values, run under all three driver choices: FX rate change across cubes, headcount change reallocating every department, a first pool value creating allocation cells, zeroing the pool removing them, a rule cell returning after its input returns, the full chain to EBITDA, cached ratio invalidation (including a ratio that reads another cached ratio), rounding across many deltas, alternate hierarchies, chunk granularity, and totals maintained by delta |
| `tests/test_incremental_random.py` | Hypothesis state machines that generate random sequences of Finance and FX writes and reads, and compare every leaf cell and 60 watched totals with the full recompute after every step. Four engine configurations vary the driver choice and the chunk dimensions (none, two, all). A fixed random sequence also runs on the generated tiny model. Failures shrink to the shortest reproducing sequence |
| `tests/mutants/run.sh` | Checks the tests themselves. It injects six realistic bugs into the engine, one at a time, and fails if any bug goes undetected: stale cached ratios, totals not updated by deltas, rule reads through totals missed, cross-cube changes not propagated, rule cells forgotten when they go empty, and a cached ratio losing the footprint of a cached ratio it reads |

Run a longer soak with `HYPOTHESIS_PROFILE=soak .venv/bin/python -m pytest tests/test_incremental_random.py`.

**Not covered by these tests.** Structure changes and concurrent readers, which do not exist yet. Sandboxes, spreading, string cells and attributes are covered by the API tests and the Rust parity tests instead.

## Agent API and MCP server

`api.py` implements the design doc's thirteen operations, and `mcp_server.py` serves them as MCP tools over stdio. Register it with any MCP client, for example Claude Code:

```bash
claude mcp add niisa -- /path/to/niisa/.venv/bin/python -m niisa_ref serve /path/to/generated/tiny
```

**Conventions.** A cell is `{dimension: element}`; a dimension left out uses its top element, and one with no single top element (such as Measure or Scenario) must be named. Fixed-point values are exact decimal strings and float values are numbers. Every response carries its context: cube, base or sandbox, and the base version. Every error gives the problem, the valid options and a suggestion; an unknown element lists its closest names.

**State.** The base is an incremental engine with a version that rises on each commit. A sandbox is a copy of the base engine plus its own ordered writes. Writes are checked as a batch before any is applied, and an `op_id` makes a retry safe. Commit requires a validation since the last write and a sandbox that is current with the base; `refresh_sandbox` rebases and reports cells both sides changed (the sandbox's value wins). `explain_cell` includes each cell's committed change history.

**Spreading.** A write to a total must name `proportional` (follows the existing inputs under it, or another slice's with `shape_from`, such as `{"Scenario": "Actual"}`), `equal` (every leaf input cell gets the same share), `repeat` (every leaf input cell gets the value itself, such as one price for many products; modes `set` and `add`, no pattern remembered), or `last_pattern` (repeats the exact shares the total was last spread with). **Spread safety**: a spread may fill at most `max_new_spread_cells` cells that hold no input, a model setting (`"settings": {"max_new_spread_cells": 1000}`, the default) that describe_model reports and a caller cannot raise; inputs already there do not count, and each spread in the response gives its `new_cells`. `mode` is `set` (the total becomes the value; inputs outside the pattern are cleared) or `add` (the value lands on top of what is there; leaf writes take `add` too). An empty value (`""` or null), as on a leaf, clears: it spreads zero, so `set` clears every input under the total and `add` changes nothing (a proportional spread of zero needs nothing to follow, so it works on an empty total too and leaves the remembered pattern alone); a value that is not a finite number is a `DataError`. Every spread hits the value exactly, using largest-remainder rounding: each cell is rounded down to the cell type, and the units left over go one each to the cells with the largest fractional parts, so every cell is within one unit of its exact share. The response gives the total before and after.

**Spread patterns.** Each spread remembers the exact shares it used for its total, in the sandbox, and on commit in the base. `last_pattern` repeats them, so a total spread down to a small value, or to zero, can be spread back up in its original shape; respreading proportionally from the current values cannot, because rounding has already flattened or erased the shape. A commit only records the totals that sandbox spread, so it never replaces a newer pattern with a stale copy, and a refresh keeps the sandbox's own patterns. `explain_cell` on a total shows how it was last spread. Patterns are kept per total cell and live in memory with the rest of the Stage 1 state. A total that includes rule-calculated cells, or mixes types, is refused with a suggestion.

**Writing without a sandbox.** `write_cells` with no `sandbox` writes and commits in one step: the cells are checked first, and nothing is committed if any fails. Writes of more than 10 cells return a summary (cells written and cleared, and each spread's total before and after) instead of listing every cell; `diff_sandbox` lists them. `describe_model` shows whole hierarchy outlines for dimensions of up to 60 elements, so an agent can find names and weights without searching.

**Rollback.** `create_sandbox(revert_version=N)` makes a sandbox holding the values from before commit N, skipping (and listing) cells a later commit changed again; committing it applies the rollback. `commit_sandbox` validates by itself, so `validate_sandbox` is optional.

**Usage reporting.** `serve --log FILE` (or `NIISA_CALL_LOG`) appends one JSON line per tool call: time, tool, server milliseconds, and request and response size. `python -m niisa_ref usage-report [TRANSCRIPT]` joins that log with a Claude Code session transcript and reports, per prompt: wall time, model time, model requests, tokens (new, cache write, cache read, output), molap calls with their round-trip and server time, and other tool calls. With `--hook` it runs as a Claude Code Stop hook and prints a one-line summary after each turn that used molap. In the first agent test, server time was under 40 ms per call; almost all of each turn was model time and the number of calls.

**Stage 1 limits.**

- No validation rules exist in the model format yet, so `validate_sandbox` checks that writes are valid inputs and that the sandbox is current.
- No transaction store exists, so `drill_through` returns the input leaf cells under a cell, largest first, and says so.
- The MCP layer is a minimal stdio implementation (initialize, ping, tools/list, tools/call), because the official Python SDK needs Python 3.10 and this project supports 3.9.
- Startup builds the incremental engine from the inputs: instant on the tiny preset, about 100 s at 30,000 input cells (standard preset). After that, on 30,000 cells, sandboxes take about 1 s to create or refresh (an engine copy), reads and writes take under 0.1 s, and `explain_cell` on a top-level total takes about 1.6 s.

**Testing.** `tests/test_api.py` checks every operation on the hand-built model, with the full-recompute evaluator as the oracle for sandbox and base state after random write, commit and discard sessions. It also runs a full MCP session against a server subprocess. Three planted bugs each fail them: no rounding fix in spreads, commit without the stale-base check, and refresh dropping the sandbox's writes.

## Stage 1 agent evaluation harness

`niisa_eval/` runs the design doc's interface-first agent evaluation: the same tasks, on the same model and data, through three interfaces.

| Interface | What the agent gets |
| --- | --- |
| `molap` | The thirteen operations of `api.py`, with the MCP server's tool schemas |
| `sql` | DuckDB tables of the input cells, FX rates, hierarchy edges, elements and the change log, a written catalog that states the rules, and one tool that runs any SQL statement |
| `semantic` | A metrics layer: named metrics (revenue, opex, ebitda, margin_pct, headcount, ...), dimensions with levels, filters and group by over the groups that hold data, and leaf-level writes saved straight to the data. Its numbers come from the reference engine, so rules and totals are always right; it has no sandboxes, spreads, history or explanations |

The design doc's third baseline, an existing planning product, is left out: it needs an account with such a product.

**Tasks** (`tasks.py`) come in two sets. Prompts are identical across interfaces and name no tools. Each task has an oracle that runs on the molap API over the same base data; the reference evaluator underneath is the oracle for every total and rule value.

- **Basic (t1 to t8, tiny preset):** a budget-versus-actual cycle. A top-level variance, the largest overspend by department, a ratio at a total, a leaf write, a 10% uplift that keeps its shape, a headcount move that changes an allocation, a what-if that must leave the plan unchanged, and a budget set in the shape of actuals.
- **Harder (h1 to h5, standard30k):** five currencies with real rates, 8-level hierarchies, and three scenarios over two years.
  - h1: a non-linear what-if through the allocation rule.
  - h2: a group-wide 3% forecast cut (929 cells) where each currency's total must be exact to the cent.
  - h3: undo an earlier upload exactly while keeping a later edit to one of its cells.
  - h4: copy a year of actuals into next year's forecast at +4%.
  - h5: margin % for a product branch over translated amounts.

**Starting state.** Every interface's base is built from one molap Api, so data and committed history are identical. A task can commit changes before the run (`setup`; h3 commits the bad upload and a later edit). SQL sees that history as a `change_log` table; the semantic layer has no history, by design.

**Scoring** (`scoring.py`) checks the submitted answer against the oracle with a tolerance per key (amounts 0.05, the what-if 1.00, ratios 0.0005, given as a ratio or a percent) and compares the final stored inputs with the oracle's, cell by cell. Spreads may differ from the oracle by 0.02 per cell and 0.05 to 0.10 in total, for rounding. A run passes when both the answer and the final state are right.

**Running.** Agents reach a run only through `scripts/ev`, which keeps each run's state in its own directory under `generated/eval/runs/` and logs every call:

```bash
scripts/ev setup                       # base states and oracle results (about 7 minutes: the standard30k engine)
scripts/ev new-run sql t5_uplift_spread --rep 1    # prints the run id, e.g. t5-sql-1
scripts/ev tools t5-sql-1              # what the agent calls first
scripts/ev call t5-sql-1 sql '{"query": "select count(*) from finance"}'
scripts/ev record-usage t5-sql-1 --tokens 37000 --tool-uses 8 --ms 30000 --model sonnet
scripts/ev score && scripts/ev report
```

Tasks that ask only for a change (h2 to h4) take `{"done": true}` as their answer; the final state is what is scored. h2 checks each currency's total exactly (`total_group`).

`tests/test_eval.py` checks that every task can be solved through each interface using only what that interface offers (the SQL solutions use only the catalog), and that the scorer fails wrong answers, a what-if that changes the plan, a spread in the wrong shape, and an undo without history. The standard30k tests use the bases from `scripts/ev setup` and are skipped until it has run.

## Limits

- The evaluator is meant for small models. It holds everything in Python dictionaries and recomputes from scratch, so use it on models up to about a million input cells. On the standard preset, a top-level EBITDA read takes about 4.5 seconds at 100,000 input cells and 40 seconds at 1 million. The generator itself scales to the full preset sizes.
- Not yet covered: structure changes, and drill-through to transactions. Sandboxes and spreading live in the agent API (single process, in memory), on top of the engines.
- Cross-cube references do not take part in the cycle check.
