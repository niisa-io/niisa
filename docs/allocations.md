# Allocations that tie out: `allocate()`

A rule written as `pool * driver / driver_total` rounds each part on its own, so the parts of one pool can miss it by a few cents. When the driver total is 0, the whole pool goes nowhere and nothing says so. `allocate(pool, driver, driver_total)` makes the parts sum to the pool exactly, and validation reports a pool that was not allocated.

## Meaning

```
rule RebatesAlloc for leaves: [Version:{Actual, Budget, Forecast}, Currency:AUD, Sales Measure:Rebates, Co-op & Allowances] =
  allocate(Rebates![Rebate Measure:Total Rebates & Allowances, Key Account:attr(Customer, "Key Account")],
           [Sales Measure:Gross Sales],
           Monthly Sales![Currency:AUD, Customer:attr(Customer, "Key Account"), Product:Total Products, Sales Measure:Gross Sales])
```

- **Group.** A rule cell's group is every cell of the same rule that meets three conditions. It reads the same pool cell and the same driver total cell as its own. It has the same scale. And its driver cell counts in that total: the driver is in the same cube as the total, and on each dimension it has the same element, or a leaf under the total's element with a non-zero weight. Then any change to a member's driver changes the total, so every engine recalculates the whole group together. A part whose driver does not count in its total is a group of one: it is rounded on its own, exactly as `pool * driver / total` is today. The "parts fall short" warning reports its pool.
- **Exact share.** Each cell's exact share is `pool × driver / driver_total`, in exact fractions, as `/` is today.
- **Rounding.** The parts are rounded to the cell's scale by largest remainder, as spreads already do (`write.rs largest_remainder`):
  1. Each part is first rounded down.
  2. Any units still left over go to the largest remainders.
  3. A tie goes to the cell that comes first in coordinate order.
- **What the parts sum to.** The group sums to its exact total, rounded once: `round(pool × Σ driver / driver_total)`. That equals the pool whenever the driver total is the sum of the group's drivers, which is the usual case.
- **Driver total 0.** Every part is empty, as `/` gives today. The pool is reported as not allocated (below).
- **Negative pools and drivers.** These work as they do in spreads: rounding down is towards minus infinity.
- **Arguments.** The pool, the driver and the driver total are each a reference to one cell.
- **Where it can be used.** Only in rules for leaves (`leaf_only`), whose cells are stored. A rule for totals, or one calculated on read, is refused with a suggestion.
- **Expression shape.** `allocate(...)` must be the whole expression of the rule. Wrapping it (`allocate(...) * 2`) is refused, because rounding by group belongs to the rule's own cells.

## Validation

`validate_sandbox`, `commit_sandbox` and `save_rule` report, under `rule_warnings`, each `allocate` rule with pools whose parts do not sum to them, the pool rounded to the parts' places (a fixed(4) pool shared into fixed(2) parts ties out to the cent): `pools_not_allocated` (the count) and up to 3 examples. Each example has `pool` (its cube and cell), `value`, `allocated` (the sum of its parts), `left`, and a `reason`:

- **"no part reads it: its driver total is empty or 0".** No cell has a driver, or the total reads 0.
- **"the parts fall short: the driver total is not the sum of the parts' drivers".** This is usually a total read at the wrong level, or one covering cells the rule's area leaves out.

The pools looked at are the ones the parts read, plus the leaf input cells of the pool's cube in the rule's area. The rule's area means the reference's fixed elements, and the elements the target names on the dimensions it shares with the pool. Pools held at a total that no part reads are not found. As with the other rule warnings, only what the sandbox changed is reported: a pool that is already in that state in the base, with the same value and the same allocated sum, is left out.

`explain_cell` on a part adds `allocation`: the part rounded on its own (`own_rounding`), and a note that the pool's parts are rounded together.

## How the engine does it

- **Building an engine** (`populate_rule`): every cell of the rule is evaluated anyway. The exact shares are grouped by their (pool cell, total cell) pair, and each group is rounded together.
- **A write's propagation** (`propagate`): any change that can move a group's rounding (its pool, its total, a member's driver, which the total counts, or a member joining or leaving, which changes the total) puts every reader of the pool or total in the batch. The dependency search already does this for every rule. So a batch always holds whole groups, and it is rounded group by group, with no widening.
- **Cost.** One exact evaluation per part, as today, plus a sort by remainder within each group. Groups are as large as the pool's spread (one key account's customers × products).

## Reference and tests

- **The Python reference** (`niisa_ref`) evaluates `allocate` directly from its definition: for a cell, it lists every cell of the rule, keeps those with the same pool and total cells, and rounds them together. It is slow, plain and independent of the engine's batching.
- **Parity tests** compare both engines on writes, structure changes and sandboxes that move cells between groups, change a driver to 0, empty a pool, and so on.
- **A random property test:** in every group, the parts sum to `round(pool × Σ driver / driver_total)`, and every part is within one unit of its exact share.
- **On copies of niisa-sales**, `RebatesAlloc` and `TradePromoAlloc` are rewritten with `allocate`. Every pool is checked to tie out, and each part is compared with today's value (within one unit).
