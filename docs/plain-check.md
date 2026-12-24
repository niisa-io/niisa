# The plain check: every cell worked out again, independently, at full size

Roadmap Order item 0.6 (review H). Today the gate compares a candidate binary with main, the 242 checks cover totals, and the random tests use small models. A bug both binaries share passes. The plain check works every cell out again from the inputs, with none of the engine's shortcuts, and compares it with the engine's cells. It must be in place before sandboxes leave the server lock (item 7).

## What it shares with the engine, and what it does not

| Shared | Not shared (the plain check has its own) |
|---|---|
| The model compiler (rules parsed to `Model`) | Storage: no leaf store, views, chunks or packed keys |
| The function table (`Func::eval_q`, one function's arithmetic) | Propagation, scheduling, dependency search, `refs_into` |
| Reading inputs from disk (as the server opens a model) | Stored views, totals memo, caches, overlays, version history |
| | Which rule cells exist: its own walk from each rule's drivers |
| | Totals: a plain weighted sum of the leaves under the cell |
| | Lookups, parent/prev/next, stet, avgleaves, allocate groups: its own code |

The compiler and the function table are already checked against the Python reference on every function and rule shape. The parts that have broken this month are not shared: overlays, propagation, views, text renumbering and seeding.

## How it works

1. Open the model as the server does. Take its inputs (leaf cells no rule calculates, held inputs, text cells, link cubes' cells) as plain maps of coordinate to exact value.
2. For each rule in rank order, find the cells it may calculate. Walk every non-empty cell its driver references read, and map each back through the reference to target cells, as the reference's `_populate` does. Then evaluate each cell from its expression, with plain recursive reads: inputs from the maps, totals as weighted sums of leaves, and other rule cells evaluated on demand (memoised).
3. Compare, exactly, as whole numbers at the cell's scale:
   - every stored leaf cell of every cube (inputs and rule cells), both ways, so a missing or extra cell counts;
   - every cell of every stored view (the engine's kept totals);
   - a seeded sample of totals and calculated-on-read cells, 10,000 per cube by default.
4. Report the counts compared, the mismatches (the first 20 with both values and the rule), the time and the peak memory. Exit 1 on any mismatch.

Command: `niisa audit DIR [--models] [--cube C] [--sample N]`, read only.

## Where it runs

- **The gate:** after the full-size build, with `check.py` (its 242 checks stay). A mismatch fails the gate.
- **Tests:** in the slow suite on the generated models, and in random tests (a plain-check pass after random sessions).
- **Later:** a background auditor on a pinned version, using idle cores, and a checksum per cube per version. Separate steps, after this one.

## Budget

At full size (about 70 million cells) the plain check may take minutes and a few GB. It is single-purpose and memory-hungry, run when nothing else is. Aim: under 15 minutes and under 12 GB at full size; measured on the half-size build first.

## Decided (the user, Dec 1)

1. It shares the compiler and the function table, nothing else.
2. It compares every leaf cell, every stored view cell, and a sample of other totals.
3. Any mismatch fails the gate.
