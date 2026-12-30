# Designing a model

A good niisa model is small in the ways that cost (stored cells, rule results, structure changes) and plain in the ways people read (names, descriptions, hierarchies). Decide the design before loading data: changing structure later is possible, but slower on a large model.

## Dimensions

- **One dimension per independent way the business slices its numbers**: Entity, Account, Month, Version, and only where needed Product, Customer, Cost Centre, Employee, Currency.
- **A property of an element is an attribute, not a dimension.** An entity's currency, a product's category, an employee's start date: one value per element. Attributes cost little, rules can read them (`attr(Entity, "Currency")`), and an alternative hierarchy can group by them for reporting.
- **Another way to total is another hierarchy, not another dimension.** Products by category and by brand are two hierarchies of Product.
- **Time:** months as leaves, with quarters and years as totals, in one dimension. Then `prev(Month)` rolls a balance forward across year ends, and a year is a total you never write.
- **Versions** (Actual, Budget, Forecast, scenarios) are a dimension. Seed one from another with `copy_slice`, which is one call, instead of writing cells.
- **Measures:** a Measure dimension (Units, Price, Revenue, Rate, Comment) listed in the cube's `type_dimensions` gives each measure its cell type: `fixed(2)` for money, `fixed(4)` or more for rates, `float` for ratios nobody adds up, `text` for comments. The same element can carry a `format` for people (`#,##0` for money, `0.0%` for a margin, `#,##0.0 "FTE"`) and a `unit`; both also come through `type_dimensions`. Formats change only what shows: you still read exact values, and `formatted: true` on `read_cells` or `read_slice` adds each value's display text (with `locale`, such as `de-DE`) when you write a report.
- **Signs:** store costs positive and give them weight `-` under their totals (`-Cost of Sales`), so Gross Profit is a total, not a rule.

## Cubes

- **One cube per grain.** Sales drivers by Product × Customer × Month; the P&L by Entity × Account × Month. A rule or a link moves the totals across. Do not add Product to the P&L because one revenue line needs it.
- **Only filled cells are stored.** A cube's cost is its filled cells, not the product of its dimensions' sizes. Many dimensions are fine; filling every combination is not.
- **Keep empty what is empty.** Zero is empty in niisa: writing 0 clears a cell. A rule that gives a value everywhere in its target (a constant, `[X] = 1`) stores a cell everywhere; end conditional rules with `0` so the other cells stay empty.
- **Comments and assumptions as text cells** beside the numbers (a `Comment` measure of type `text`) leave a trail for people and other agents.

## Between cubes and models

- In one model, a rule reads another cube directly: `FX![Rate]`. Dimensions the two cubes share follow the cell.
- Across models on one server, a **link** makes a read-only cube holding a slice of the other model's cube, mapped by names or attributes. Rules read it like any cube. Use a separate model when another team owns that data or it changes on its own schedule (HR's payroll, the treasury's rates).

## Names and descriptions

- Name elements as people say them; put codes in an alias (`4001` for Sales Revenue). Both work in every call.
- Give every dimension, cube, rule and important element a `description`. `describe_model` and `explain_cell` show them, and they are how the next agent understands your model.
- Save the lists people use as **subsets** (`save_subset`): the trading entities, the top 20 customers. Every dimension already has `#_All`, `#_Leaves`, `#_Totals` and `#_Level n`.

## Before you build

Write the design down first: each dimension with its levels and rough size, each cube with its dimensions and how many cells it will fill, each rule in a line, each link. Show it to the person. A design that fills 50 million cells where 2 million would do is cheaper to change now than after the data is in.
