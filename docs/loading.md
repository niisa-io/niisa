# Loading data

`load_data` loads input cells from files and commits them in one step, so bulk data never passes through the conversation. `niisa load` does the same from the command line, while no server holds the model.

## The import folder

The server reads files only from its import folder: `import` beside the engine directory (for a model at `models/gearshop/engine`, that is `models/gearshop/import`), or the folder `NIISA_IMPORT_DIR` names. Put the files there, then name them in `file`:

- a file name, such as `"P_L.csv"`;
- a folder name, such as `"2026-03"`: every `.csv` and `.parquet` file in it, in name order (not its subfolders);
- a list of either, loaded in the order given.

Names are relative to the import folder. Absolute paths, `..` and links that lead outside the folder are refused, so an agent cannot make the server read anything else. When a name is wrong, the error lists the files that are there.

## Files

A file has one column per dimension of the cube, named as in the model (any order, case and spacing ignored; other columns are ignored), and a column named `value` or `#value`. One row is one cell.

- **CSV**: UTF-8. The separator is whichever of comma, semicolon and tab appears most in the header line. A byte order mark is ignored, quoted fields may hold the separator, line breaks and doubled quotes (`""`), and blank lines are skipped. Numbers use a point for decimals (`1234.56`, `-3`, `1.5E+2`), with no thousands separators, unless the load reads decimal commas (below).
- **Parquet**: every column is read as text, so the same rules apply to its values.

Element names may be aliases. An empty or zero value clears the cell. Text cells take the field exactly as written.

## What is checked

Every row is checked as `write_cells` checks a cell:

| Refused because | For example |
|---|---|
| `unknown element in <Dimension>` | a misspelt client |
| `targets a consolidated element` | a row for a total such as `Year` |
| `calculated by rule '<rule>'` | a row for a cell a rule calculates |
| `more decimals than its type allows` | `5030912.55665701` in a `fixed(2)` cube |
| `too large for its type` | more than 18 digits at the cell's scale |
| `not a number` | `n/a`, or `1.234,5` without `decimal: ","` |
| `wrong number of columns` | a row with a field missing |
| `text over 65536 bytes`, `text cell (mode 'add' takes numbers)`, `float cell (rule results only)` | |

By default any refused row stops the load: nothing is loaded, and the error names each reason with the first row that has it. Then:

- `round: true` rounds values with too many decimals to the cell's type, half away from zero (`10.005` becomes `10.01`), and reports how many it rounded. How many decimals a cell keeps comes from its type in the model (`fixed(2)` for amounts, `fixed(6)` for rates), so rounding is never silent.
- `skip_refused: true` loads the rows that pass, and reports the others by reason (`refused_by_reason`, with up to five rows each: file, row number, fields).
- `decimal: ","` reads values written with a decimal comma, where points group thousands: `1.234.567,89`, `-0,25`, `12,5`. A file written that way is usually semicolon-separated, or quotes its values. The model's `decimal` setting (`"."` unless set, with `set_metadata` or in `model.json`) is the default, so a model whose files all come from one such system sets it once. When values refused as not a number read as decimal commas, the refusal suggests the option. The server does not guess from the machine's locale: where a file came from decides how it is written.
- `dry_run: true` checks everything and reports what would load, be refused, cleared and changed, without loading.

## Modes and clear

- `mode: "set"` (the default): each cell in the file gets the file's value; cells not in the file keep theirs. When a file holds a cell twice, the last row wins.
- `mode: "add"`: each row is added to the cell's value; rows for the same cell add up.
- `clear`: a slice, `{dimension: element}`, whose input cells are emptied before the rows are applied, such as `{"Versions": "Actual", "Years": "2026"}` to refresh a year of actuals. A total stands for every leaf under it; dimensions left out are not restricted, so `{}` empties the whole cube. `cleared` counts the cells emptied that the file did not fill again.

## Several cubes in one call

`loads` takes the place of `cube`, `file`, `mode` and `clear`: a list with one entry per cube, each with its own `file`, and optionally `mode` and `clear`. `round`, `decimal`, `skip_refused`, `dry_run` and `op_id` apply to the whole call. Every cube's rows are checked before anything loads, and they commit together as one version, so a revert undoes them together.

```json
{"loads": [{"cube": "Sales", "file": "2026-03/sales.csv"},
           {"cube": "FX", "file": "2026-03/rates.csv", "clear": {"Time": "Mar"}}],
 "dry_run": true}
```

The answer has a report per cube (`loads`: files, rows, loaded, refused, cells changed) and the totals.

## Memory

Before reading anything, the server estimates the memory the load needs (about 600 bytes a row while it runs) and refuses it if that would take the server past its memory limit: `NIISA_MEMORY_LIMIT` (such as `8G` or `50%`), otherwise 80% of physical memory or the container's limit. Nothing is loaded; split the file and load the parts in separate calls, or raise the limit. `niisa load` checks the same.

## The commit

`load_data` takes no `sandbox`: it always commits to the base, so `dry_run: true` is the way to look first. A load is one commit: one new version, with every changed cell in each cell's history (`explain_cell`), so `create_sandbox` with `revert_version` undoes it like any commit. The server keeps a load's history in a file of its own, `loads/v<version>-<cube>.load` in the engine directory, which the commit log names, so a load of millions of cells keeps commits, checkpoints and restarts fast (keep these files: explain_cell and reverts read them). Every other commit's history moves into the same folder at each checkpoint, one file per cube (`loads/h<version>-<cube>.hist`), and leaves memory and `state.json`; a model whose `state.json` still holds history moves it there at its first checkpoint. At 1M rows: a first load in about 4 s, a load in mode `add` onto it in about 7 s, and a restart in under 3 s, most of it syncing the files to disk (`benchmarks/load_8a6.py`). Open sandboxes then need `refresh_sandbox`. `op_id` makes a retry safe: the same `op_id` returns the first answer, also after a restart. Loads go straight to the base (no sandbox): `dry_run` is the way to look first.

## Dimensions: load_dimension

`load_dimension` loads a dimension's elements, parents, weights, types and attribute values from one table: `file` (CSV or Parquet in the import folder, or a list or folder of files with the same header) or `rows` (objects, for small loads). Columns: `element` (required), `parent` (blank: no parent from that row), `weight` (default 1), `type`; every other column is an attribute, declared as text if the dimension does not have it. An element may have one row per parent.

- By default it only adds: new elements under the parents the table gives them (a new element with children and no parent becomes a new hierarchy named after it), existing elements under new top elements, and attribute values that differ (an empty field leaves a value as it is). What the table would change beyond that is listed in `not_applied`.
- `move: true` also gives existing elements the table's parents and weights (elements whose rows give no parent stay where they are). `delete: true` deletes existing elements the table does not list, with `delete_element`'s checks.
- A dimension name the model does not have creates the dimension.
- With `sandbox`, the steps are made there; otherwise in a sandbox of its own that is committed as one version (revert it to undo the load). `dry_run: true` makes the steps in a sandbox it discards and reports the counts.

**A new dimension with typed attributes, from a file.** `load_dimension` declares the columns it has not seen as text, so declare numeric and date attributes before their values arrive:

1. `load_dimension` with `ignore_columns: true` loads the elements and parents alone (it creates the dimension).
2. Declare the attributes with their kinds: `add_attribute` for text, alias, numeric and date.
3. `load_dimension` again with the same file loads the attribute values into the declared kinds.

A numeric attribute value of 0 is stored as empty, as a zero cell is, so the commit counts it as no change. Use 1 and empty, not 1 and 0, for flags.

A new element under an existing leaf is refused (that would turn the leaf into a total); changing an existing element's type is reported, not applied.

## From the command line

```bash
niisa load ENGINE_DIR CUBE FILE.csv|FILE.parquet [--replace] [--strict] [--round] [--decimal ,]
```

Reads the same files with the same checks, merges the rows that pass into the cube's data (`--replace`: instead of it) and reports the refused ones (`--strict`: loads nothing if any is refused). It needs the engine directory to itself: stop the server first.
