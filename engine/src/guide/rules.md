# Rules

```text
rule <name> for leaves|totals|all: <target> = <expression>
```

Save rules with `save_rule` in a sandbox, check a few of their cells, then commit. The full syntax and every function: the model format's Rules section, and `list_functions`.

## The three levels

| Level | Calculates | Use it for |
|---|---|---|
| `for leaves` | leaf cells; totals add them up like inputs | price × quantity, FX translation, allocations |
| `for totals` | only cells with a total in them; leaves keep their inputs | an average or a closing balance shown at totals |
| `for all` | every cell of the target, totals from totals | ratios such as margin % |

## What a rule costs

- A `for leaves` rule into **fixed-decimal** cells (`fixed(2)`, the default) **stores** its results: one cell for each result that is not empty. Reads are then as fast as inputs, and a write recalculates only the results that depend on the cells it changed. A rule over 100 million cells stores 100 million cells: count before you save it.
- A rule into **float** cells, and every `for totals` result, **stores nothing**: it is worked out when read. Cheap in memory; each read does the work.
- A result is empty where its inputs are empty, so a rule over sparse inputs stays sparse. A rule that reads no cell (a constant) fills its whole target.

## Writing rules

- **References.** `[Revenue]` is the cell being calculated with Revenue in place. `FX![Rate]` reads another cube: shared dimensions follow the cell, others must be named. Never name a shared dimension in the reference.
- **Targets over many elements.** Name a subset instead of listing elements: `[Time Index:MTD, Date:{Weeks}]` covers every member of the Date subset Weeks, and follows it when weeks are added. The subset must be fixed by structure (a hierarchy stage, a pattern on names such as `{"text": {"regex": "-W\\d{2}$"}}`, or a picklist); one that changes with attribute or cell values is refused. Standard subsets work too: `{#_Leaves}`, `{#_Level 1}`.
- **Lookups.** `FX![Rate, Currency:attr(Entity, "Currency")]` reads each entity's own currency rate.
- **Conditions.** `if(Version = "Actual", stet, [Units] * [Price])` lets people type Actual and calculates the rest. End a conditional with `0` to leave cells empty: `if(attr(Entity, "Region") = "APAC", [Sales] * 0.02, 0)`.
- **Roll-forward.** `[Opening] = if(Month = "Jul-25", stet, [Closing, Month:prev(Month)])` and `[Closing] = [Opening] + [Movement]`.
- **Division** by zero or empty gives empty, never an error. `allocate(pool, driver, driver total)` shares a pool out so the parts add up to it exactly.
- **Order.** A cell takes the first rule, in the order listed, whose target contains it. Put narrow rules before broad ones.
- A misspelt element is refused when the rule is saved, with the closest names.

## When a number is wrong

1. `explain_cell` on the cell: its rule, the inputs it read, and its history.
2. `explain_cell` with `trace: true` follows calculated cells back in one call and says where the chain stops: an empty divisor, an empty lookup, an input nobody filled.
3. `validate_sandbox` and `commit_sandbox` answer with `rule_warnings`: each rule that left cells empty, how many, with examples, and `blank_attribute` when an attribute it reads is blank.
