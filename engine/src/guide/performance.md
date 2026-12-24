# Performance

niisa keeps models in memory and works on every core. Measured on one Linux server with 12 cores and 23 GB of memory, on a realistic model of 87 million cells (with rules and links to another model) and on one cube of a billion cells:

| What | At what size | Time |
|---|---|---|
| One cell read; one cell written and committed | up to 1B cells | under 0.1 s; under 0.2 s |
| A total read; a slice of 20 by 10 totals | 1B cells | 0.002 to 0.03 s; 0.06 to 0.08 s |
| A grid of totals, 1,000 rows by 12 columns | 87M cells | 0.6 to 0.7 s |
| Commit a sandbox, 50 readers and 50 writers at once | 87M cells | 1.2 to 1.7 s median |
| Spread onto a total (500,000 cells), then commit | 1B cells | 4.8 s, then 2.3 s |
| Load cells from a file | 10M cells | 18.7 s |
| Reorder a dimension | 87M cells | under 0.4 s |
| Restart and serve again | 1B cells | 124 s |

Memory is about 16 bytes per stored cell (a billion cells in under 16 GB), plus the text of names and attributes.

## Cheap

- Reads, of any number of totals: totals are summed on read, in parallel.
- Many agents at once: reads share the model; each sandbox's writes, reads and diffs run beside every other's.
- Writes in a sandbox: they touch only the cells written and the rule results depending on them.
- Seeding a slice with `copy_slice`; spreading a total with `write_cells` and a `spread`.

## Costly, and what to do instead

| Costly | Instead |
|---|---|
| Hundreds of `write_cells` calls of one cell | one call with many cells, or a spread onto a total |
| More than a few thousand cells through the conversation | a file in the import folder and `load_data` (`dry_run: true` first) |
| `read_slice` of a whole hierarchy | a parent with `top` or `limit`; a subset; `drill_through` for the largest inputs |
| A `for leaves` rule over a huge target | a `for totals` rule or a `float` target, worked out on read; or a narrower target |
| Many small commits | fewer, larger sandboxes; each commit makes every other open sandbox one version behind |
| Structure changes on a large model (adding elements takes seconds, deleting or moving can take minutes) | settle the design first; batch structure changes into one sandbox |
| Calls one after another that do not depend on each other | one `batch` |

## Limits that protect the server

- **Work budget:** a call that works longer than 300 s (by default) is stopped and changes nothing. Usually a rule that recalculates far more than intended: check it with `explain_cell` on a few cells.
- **Sandbox size:** 10 million changed cells (rule results included). Commit and go on in a new sandbox.
- **Spreads into empty cells:** at most `settings.max_new_spread_cells` (1,000 by default) empty cells per spread. Use `shape_from` to follow another slice's shape instead.
- **Memory:** a model must fit in the machine's memory, and niisa refuses work that would take it past its limit.
- **History** reaches back 90 days.
