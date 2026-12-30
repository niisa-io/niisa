# AGENTS.md

Instructions for AI agents working **on** niisa (contributing code) or **with** niisa (using it as a planning engine). Humans are welcome to read it too.

niisa is an in-memory MOLAP planning engine designed for agents as its primary users. Licensed AGPL v3 only; the examples and tool schemas are Apache 2.0 (README, Licence).

niisa is in early development. This file describes what exists today.

---

## Part 1: Using niisa

### Pick an interface

Getting connected: `niisa init` sets up `~/.local/niisa/models` with the sample model Hockey Stick, and `niisa mcp-config CLIENT` adds niisa to Claude Desktop, Claude Code or Cursor, running `niisa connect --start FOLDER` per session so every session shares one server. Over the network, or from a client that takes a URL, the server answers MCP over HTTP (`--http`) with a bearer token per agent; each agent's commits carry its principal, and it sees only the models and cubes it is granted ([running.md](docs/running.md#mcp-over-http), [access.md](docs/access.md)). The limits that matter while you work: open sandboxes are lost on a server restart (commit what you want to keep), history reaches back 90 days, and each call has a work budget (300 s by default); the full list is in the README's [Limits today](README.md#limits-today).

1. **MCP** (the interface for planning): `niisa serve DIR` runs an MCP server on stdio for one model. `DIR` is the engine directory `niisa compile` writes (see Build a model). `niisa serve FOLDER --models` serves every model in a models folder (each a folder holding `engine/`), and agents create more there with `create_model`.
2. **REST API**, for scripts and tools that do not speak MCP: with `--http`, every tool answers at `POST /v1/tools/{tool}` (arguments as the JSON body, the tool's answer back), with an OpenAPI description at `GET /v1/openapi.json`, the same tokens and rights, and a one-file Python client in `clients/python/` ([rest-api.md](docs/rest-api.md)).
3. **Command line**: `niisa` commands set up, compile, load, check, dump and serve models (`niisa --help`).
4. **Niisa Explorer, for people** (read-only): `niisa serve ... --ui 8765` also serves a browser view of the same models on 127.0.0.1:8765, and `niisa ui DIR [--models] [--open]` serves it alone. It prints a link carrying an access token (`--ui-url-file PATH` writes it to a file). Give the person that link when they want to see the model: cubes and rules, dimension outlines, a pivot grid with drill-down, and explain on any cell. It runs only read tools, so it is safe beside your work. See [docs/ui.md](docs/ui.md).

### Tools

| Tool | Use it to |
|---|---|
| `guide` | Read how to use niisa well, by topic: `start` (call it first), `design`, `rules`, `performance`, `building`, `swarm`. Any connected session may call it. |
| `create_model` | Create an empty model (a database) in the server's models folder, then build it in a sandbox with `add_dimension` and `add_cube`. |
| `rename_model` | Rename a model (refused while it has open sandboxes). |
| `delete_model` | Move a model to the trash (refused while links read it or sandboxes are open); `restore_model` brings it back. |
| `restore_model` | Bring a deleted model back from the trash. |
| `copy_to_model` | Copy a dimension, or a cube with the dimensions the target lacks, and their input cells, from one model into a new sandbox of another. |
| `export_model` | Write a model as one package file (`<model> v<version>.niisa.tar.gz`) in the models folder's `packages/` folder: its structure and committed input cells, without history or open sandboxes. Give the file to someone to import. |
| `import_model` | Make a new model from a package file in the `packages/` folder (`name` to call it something else). Links to models the server lacks keep their exported values, and the answer lists them. |
| `describe_model` | See cubes, dimensions, hierarchies, measure types, rules and open sandboxes. **Call this first.** On a server holding several models, without `model` it lists them. With `cube` or `dimension` shows just that part (a dimension's outline up to 500 elements). |
| `search_elements` | Find elements by name or alias (partial, case-insensitive), with their parents. |
| `read_slice` | Read a bounded grid: one dimension on rows, optionally one on columns, the rest fixed by a filter. |
| `read_cells` | Read up to 500 exact cells, totals or leaves. |
| `create_sandbox` | Start a private sandbox from the base, from another sandbox, or from before a given commit. |
| `write_cells` | Write leaves, or spread a value onto a total (`spread`, `shape_from`, `mode: "add"`). |
| `diff_sandbox` | See what a sandbox changed, what changed in the base since, and any conflicts. |
| `refresh_sandbox` | Rebase a sandbox onto the latest base, keeping its writes. |
| `validate_sandbox` | Check a sandbox without committing. `rule_warnings` lists rule cells your changes left empty because a divisor or a lookup (such as a blank attribute) was empty. |
| `commit_sandbox` | Validate and apply a sandbox to the base; returns the new version. If the base moved, it refreshes the sandbox first and commits unless the same cells changed. |
| `discard_sandbox` | Drop a sandbox and its writes. |
| `copy_slice` | Copy a slice's number inputs onto another (a year, a version, an entity), times a `factor`, in a sandbox or directly: `source` {"Year": "2025"} to `target` {"Year": "2026"}, `filter` for the other dimensions, `mode` set or add. |
| `load_data` | Load input cells from CSV or Parquet files in the model's import folder, checked and committed in one step (`mode: "add"`, `clear`, `round`, `decimal: ","`, `skip_refused`, `dry_run`; `loads` for several cubes in one commit). |
| `load_cube` | Add a new cube and load its data from files in the import folder whose columns name existing dimensions and a value column (as a cube export writes it): checked against the new cube first (`dry_run`), then the cube and its data are committed (two versions); `description`, `default_type`, `round`, `decimal`, `skip_refused`. |
| `export` | Export from the committed model as CSV text (up to 10,000 rows) or a file in the import folder: a cube's inputs (`rule_values: true` adds rule results), a dimension (`element,parent,weight,type`, the shape `load_dimension` reads), a dimension's attribute values, or a cube's rules. |
| `save_subset` | Create, replace or delete a named subset of a dimension in a sandbox (with `owner` and `scope`); commit makes it part of the model. |
| `save_grant` | Give a role a right (none, read or write) on an element or shared subset of a dimension, or take it away, in a sandbox; a caller cannot name or search for elements its roles may not read; describe_model and reads are not cut by them in this version. |
| `save_rights` | Give a role a rights rule on a cube or a slice of it, or take it away, in a sandbox: one line of the rule language whose result is "none", "read" or "write", such as a status cube that locks a month; describe_model lists each rule and the dimensions it varies over. |
| `check_rights` | Model admins: each role's right on a dimension's elements as its grants work out, with the grant that decides each; in the base or a sandbox. |
| `save_rule` | Add, replace, move or delete a cube's rule in a sandbox; refused if a rule would calculate a cell holding an input. Reads in the sandbox use the new rules; commit makes them part of the model. |
| `set_metadata` | Change descriptions, an element's unit, add aliases, or change the model's settings, in a sandbox. |
| `add_elements` | Add elements in a sandbox: outline lines under an existing total, a new hierarchy, or standalone leaves. Only additions. |
| `add_dimension` | Add a dimension (a format 1 dimension object) in a sandbox. |
| `add_attribute` | Declare an attribute of a dimension in a sandbox. Load many values with `load_dimension` (a column per attribute, one call); write a few with `write_cells` to `#_<Dimension>`. |
| `add_cube` | Add an empty cube (a format 1 cube object, with rules) in a sandbox. |
| `restructure_cube` | Change a cube's dimensions in a sandbox; built so far: `order`, the order describe_model, export and the Explorer show them in (metadata: cells, rules and calls are unchanged). |
| `rename` | Rename an element, dimension, cube or attribute in a sandbox; everything that names it follows (rule texts included) and its data stays. |
| `delete_element` | Delete an element in a sandbox; refused while a rule, subset, link or the default names it. Its cells are cleared and counted, its children stay; reverting brings it back with its cells. |
| `delete_cube` | Delete a cube in a sandbox; hidden with its rules and cells (refused while rules or links read it); reverting brings it back. |
| `delete_attribute` | Delete an attribute in a sandbox (refused while a rule, subset, the display alias or another model's link uses it); its values are cleared; reverting brings it back. |
| `delete_dimension` | Delete a dimension no cube uses, in a sandbox; hidden with its attribute values; reverting brings it back. |
| `save_link` | Add or replace a link (a read-only cube holding a slice of another model's cube), in a sandbox; the server checks its source; filled once committed. |
| `delete_link` | Delete a link, in a sandbox (refused while rules read it); reverting brings it back. |
| `list_functions` | The functions and operators rules can use, with how to write each and an example. |
| `load_dimension` | Load a dimension's elements, parents, weights, types and attribute values from a CSV/Parquet file or rows; adds by default, `move` and `delete` when asked, `dry_run` to preview. |
| `move_element` | Move an element (with what is under it) to another parent, reweight it, share it under a further parent, or take it out of one, in a sandbox; its cells stay and the answer lists the totals that change. |
| `apply_model_document` | Make a sandbox's structure a whole model document (describe_model's `document`, changed): the difference becomes the structure changes above, all or nothing. |
| `undo_structure` | Take back a sandbox's latest structure changes. |
| `explain_cell` | Find out why a cell has its value: its input, its rule and the rule's inputs, or the leaves that sum to it, plus its history. `trace: true` follows a chain of rules back to where it breaks. |
| `drill_through` | List the input leaves under a cell, largest first. |
| `batch` | Make several of the calls above in one, in order (up to 25); stops at the first refused call. |
| `server_log` | Read the server's log, newest first: why a call was slow or refused, a model that could not be opened, how the server started (`startup: true`). Filters by level, kind, model, tool, time and words (`text`); call arguments are left out. |
| `report_issue` | When niisa does something wrong or confusing, write an issue ready to file: your `summary`, the version, the model's shape and rules, and the call and answer (by default your last refused call). Element names only where the call named them; `include_elements` and `include_values` add more, only when the person agrees. Sends nothing; show it to the person. |
| `activity` | Who changed what: a model's commits newest first, or only those that changed one cube or dimension, with who, the call, the sandbox, cells per cube and structure changes. Filters by who, tool, sandbox, time and words (`text`); `version` with `cube` gives that commit's cells, old and new. |
| `list_access` | Server admins only (these six are offered only to a server admin, on a server with an access store, [access.md](docs/access.md)): principals and their roles, grants, and tokens (never the token itself). |
| `create_principal` | Server admins: add or change a principal (an agent or person a session acts for) and its roles, or remove it with its tokens. |
| `create_token` | Server admins: a token for a principal, shown once, optionally narrowed to some models or read only; expires in 90 days unless told otherwise. |
| `revoke_token` | Server admins: revoke a token; a session using it is refused from its next call. |
| `grant` | Server admins: give a role none, read, write or admin on a model, or none, read or write on one of its cubes. Without a right, a call answers `AccessDenied`; a model or cube you may not read answers as one that does not exist. |
| `revoke` | Server admins: take a role's grant away. |

Every parameter of every tool: [`docs/tools.md`](docs/tools.md). Every feature and where it is documented: [`docs/README.md`](docs/README.md).

Every tool takes `model`, the model to work on by name; it may be left out when the server holds one model. A `batch` works on one model.

Two refusals come from the server, not your call: `ModelUnavailable` (the model could not be opened; the others are served, and the problem is in the answer and in `server_log`) and `SafeMode` (the server was started read only, to look at models after a problem: reads work, writes wait for a normal restart). Neither is fixed by retrying; tell the person running the server.

Three more say what state a model or its disk is in. `ModelOpening`: the model is still opening after a start; nothing was changed, so make the call again in a little while (`describe_model` without `model` lists each model and its state). `DiskFull`: the disk has no room for a commit; nothing was changed, reads and open sandboxes go on, and the person running the server has to free space. `NotSaved`: the disk refused a commit partway; the model was opened again as its last commit left it, without its open sandboxes, so check its version before making the change again. An answer with `model_warnings` is right as far as the server can tell, but says what to allow for: usually a link to a model that is not open, whose numbers may be out of date.

Cells are `{dimension: element}` objects. A dimension you leave out reads its `default` element (`set_metadata`), else the top of its first hierarchy, else its one top element. A dimension with several top elements and no default, such as a flat Version (Actual, Budget, Forecast) or a measure dimension, has no default: name it in every cell, or set one. In answers that list two or more cells (`read_cells`, `write_cells`, `drill_through`, `explain_cell`'s top contributors, `diff_sandbox`), the dimensions every listed cell shares are given once, in `fixed`, and each cell shows only the rest.

Names starting `#_` belong to niisa. A dimension's attributes are cells of the cube `#_<Dimension>`, over the dimension and `#_<Dimension>_` (one element per attribute), read and written with the same tools as any cube. In a rule: `#_Entity![#_Entity_:Exclude FX]`.

Structure changes through the API: subsets (`save_subset`), rules (`save_rule`), labels (`set_metadata`), new elements, dimensions, attributes and cubes (`add_*`), moves (`move_element`), renames (`rename`), deletes (`delete_element`, `delete_cube`, `delete_dimension`, `delete_attribute`) and a cube's dimensions (`restructure_cube`), each in a sandbox, diffed, committed and reverted like data. `describe_model` with `document: true` returns the model document a sandbox or the base compiles from.

How sandboxes, commits and conflicts behave (what a sandbox sees while others commit, and how `refresh_sandbox` resolves conflicts): [`docs/sandboxes.md`](docs/sandboxes.md).

### Recommended workflow

1. **Inspect before you write.** Call `describe_model`, then use `search_elements` rather than guessing element names.
2. **Keep reads bounded.** Use `read_slice` with a parent and `top`/`limit` rather than whole hierarchies. An axis can take a named subset in place of a parent (`{"dimension": "Entity", "subset": "#_Leaves"}`): every dimension has `#_All`, `#_Leaves`, `#_Totals`, `#_<root> tree`, `#_Level n` and `#_Default`, and `describe_model` lists the model's own.
3. **Change numbers in a sandbox.** `create_sandbox`, `write_cells`, `diff_sandbox`, then `commit_sandbox` (or `discard_sandbox`). Give the sandbox a `name` to refer to it by that name. To see a what-if's effect on chosen cells, such as Group EBIT, call `diff_sandbox` with `cube` and `cells`: it shows sandbox, base and difference per cell. `read_slice`'s `compare_with` compares slices of one state (Budget against Actual), not a sandbox with the base.
4. **Write to leaves, or spread onto totals.** Consolidated cells are computed. Writing to a total needs an explicit `spread`: `proportional` follows the inputs already there (or another slice's with `shape_from`), `equal` shares the value out, `repeat` writes the value itself into every leaf (one price for many products), `last_pattern` repeats the last spread. A spread may fill at most the model's `settings.max_new_spread_cells` empty cells (default 1000), so prefer `shape_from` over `equal` or `repeat` when a total is empty.
5. **Seed a slice from another with `copy_slice`**, not by listing totals: Actual 2025 into Budget 2026 times 1.05 is one call (`source` {"Version": "Actual", "Year": "2025"}, `target` {"Version": "Budget", "Year": "2026"}, `factor` "1.05"). Then adjust with `write_cells`.
6. **Batch writes.** Send many cells in one `write_cells` call. A batch is atomic: it all applies, or none of it does. For more than a few hundred cells, put a file in the import folder and call `load_data` (`dry_run: true` first): see [`docs/loading.md`](docs/loading.md).
7. **Read back to verify.** Read the consolidated result after writing, and use `explain_cell` when a number surprises you. When a rule result is wrong or empty, `explain_cell` with `trace: true` follows the chain of calculated cells back in one call and says where it stops: a division by an empty divisor, an empty lookup in another cube (`reads` names the cell), or a rule that reads only inputs (`empty_reads` lists the empty ones). Read `rule_warnings` in validate_sandbox and commit_sandbox answers: each names a rule, how many cells it left empty and examples, with `blank_attribute` when an attribute it reads is blank.
8. **Use `op_id`** on writes you might retry.
9. **Make calls you already know in one `batch`.** A run of calls that do not depend on each other's answers (create a sandbox, add dimensions and a cube, write, commit; or drill several cells) goes in one `batch`. Later calls can name a sandbox an earlier one created by its `name`. The batch stops at the first refused call, and the calls before it stay done.

### Many agents at once

niisa is built for swarms: many agents planning one model together on one shared server. Give each worker its own slice (an entity, a region, a product range) and its own named sandbox; workers check their work with `diff_sandbox` and report the sandbox's name; a manager reviews it and commits. On a server with access control, give the manager admin on the model and each worker write on its cubes, each with its own token: a sandbox is its opener's, and a model admin may also read, check, commit or discard it. The full guide, with a worked example on the sample model: [docs/swarms.md](docs/swarms.md).

### Build a model

Two ways. Through MCP alone, on a server holding a models folder: `create_model` makes an empty model, then `add_dimension`, `add_elements`, `add_cube`, `save_rule` and `load_data` build it in a sandbox, committed like any change (or `apply_model_document` with a whole document). Or write the model as files, compile it, then serve it, as below. [`examples/pnl-fx/`](examples/pnl-fx/) is a complete model to start from.

```bash
niisa compile MODEL_DIR        # checks the model, writes MODEL_DIR/engine (--out DIR to choose)
niisa serve MODEL_DIR/engine   # MCP server on stdio; commits are saved in the engine directory
```

The server logs start-up, commits, refused calls, checkpoints and shutdown as JSON lines in `MODEL_DIR/engine/logs/niisa.log`; after a crash, the next start logs `previous_run_ended_uncleanly` ([docs/logging.md](docs/logging.md)).

A model directory holds:

- **`model.json`**: `"format": 1`, the name, description, dimensions and cubes. **[`docs/model-format.md`](docs/model-format.md) describes every key and rule form.**
  - **Dimensions** have hierarchies as indented outlines, two spaces per level. Prefix an element with `-` to subtract it from its parent, or with `~` to give it weight 0.
  - **Elements** can carry metadata: a type (`fixed(n)`, `float` or `text`), a description, a unit, aliases and attributes.
  - **Attributes** must be declared on the dimension as well as set on the elements, for example `"attributes": {"Currency": {"kind": "text"}}` with `"kind"` one of `alias`, `text` or `numeric`.
  - **Cubes** list their dimensions, their `type_dimensions` (where cell types come from) and their rules, such as `{"rule": "rule fx for leaves: [AUD Amt] = [Local Amt] * FX![Rate]", "description": "Translate to AUD."}`. Levels are `for leaves`, `for all` and `for totals`; `/` gives empty for a zero denominator.
  - An unknown key is an error naming the closest valid one. A document without `"format"` is the older format 0: `niisa upgrade MODEL_DIR` rewrites it.
- **`data/<Cube>.csv`** (optional): starting input cells, one column per dimension of the cube plus `value`. A model can start empty and receive its numbers through `write_cells`.

To change `model.json` after committing data, edit it and compile again into the same engine directory (stop the server first):

```bash
niisa compile MODEL_DIR        # keeps every commit when the change only adds
```

A change that only adds keeps every commit: new elements (also under existing totals), new totals over existing elements, and new dimensions, hierarchies, attributes and cubes. It can also change rules, as long as no rule comes to calculate a committed input, plus subsets, descriptions and settings. Anything else is refused with a `StructureError` that lists each change: a removal, rename, move, reweight, type change, or a leaf becoming a total. Through MCP, the structure tools make these changes in a sandbox: `rename`, `move_element`, the delete tools, `restructure_cube` for a cube's dimensions and `set_metadata` for types. For a change they do not make, write out the current model and data, edit those, and start over:

```bash
niisa model MODEL_DIR/engine --out NEW_DIR     # the model as it is now (saved subsets too) and every cube's inputs
niisa compile NEW_DIR                           # after your edits
```

`niisa init DIR` creates an empty model and compiles it, to build up from nothing. Through MCP alone, `create_model` does the same on a server holding a models folder.

### Errors

An error response says what was wrong (`problem`), the valid choices where there are some (`valid_options`), and how to fix the request (`suggestion`). Its `error` field is a stable error type, such as `DataError` or `ArgumentError`. Handle errors by type, not by message text. `InternalError` means a bug in niisa, not in the request. If the call could have changed the model, niisa opens the model again from disk, as its last commit left it, and never serves it part changed. That model's open sandboxes are then lost, and the answer's `models_reopened` names them. Write those changes again in a new sandbox, and try the failing change another way. `BudgetError` means the call worked past the server's work budget (5 minutes by default) and was stopped, with nothing changed. A write or structure change usually gets there because a rule it sets off recalculates far more cells than intended. Check that rule's reads with `explain_cell` on a few of its cells, or narrow the change. A sandbox also has a size limit (10 million changed cells by default, rules' results included): a write that would take it past the limit gets `BudgetError` too, and changes nothing. Write a smaller slice, or commit and go on in a new sandbox. Commits are never stopped.

### Do not

- Do not assume element names. Search for them.
- Do not compute totals yourself and write them back. Let niisa consolidate.
- Do not commit a sandbox the user has not asked you to commit.

---

## Part 2: Contributing to niisa

### What to work on

Outside contributions are not accepted yet ([`CONTRIBUTING.md`](CONTRIBUTING.md)). This part describes how niisa itself is built and tested, for agents working on a copy.

### Setup

Requires Python 3.11+ and a Rust toolchain (stable, via rustup).

```bash
git clone https://github.com/niisa-io/niisa.git && cd niisa
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
```

### Build, test, lint

```bash
(cd engine && cargo build --release)       # builds engine/target/release/niisa
.venv/bin/python -m pytest -q              # fast suite; builds the engine itself
NIISA_SLOW=1 .venv/bin/python -m pytest -q # adds the slow parity and replay tests (serial: about 4 hours at full size)
NIISA_SLOW=1 PYTHON=.venv/bin/python scripts/test-parallel.sh  # the same, side by side (8 workers), then the timing tests (marked serial) alone
```

The fast suite must pass before you open a PR, and the slow suite must pass for changes to the engine, rules or storage. No linter or formatter is configured: match the style of the surrounding code.

### Try a model

```bash
.venv/bin/python -m niisa_ref generate --preset tiny --out generated/tiny  # model and data files
.venv/bin/python -m niisa_ref export generated/tiny                        # writes generated/tiny/engine
engine/target/release/niisa serve generated/tiny/engine                    # MCP server on stdio
```

`generated/` is not committed. Large models (the 10M-cell presets) take several GB on disk.

### Repository layout

```text
engine/       The Rust engine and MCP server (crate and binary `niisa`)
niisa_ref/    Python reference: model format, rule language, naive evaluator, data generator,
              export to the engine, and a reference MCP server that defines correct behaviour
niisa_eval/   Agent evaluation: tasks, scoring and harness
clients/      The REST API's Python client (one file, standard library only; Apache 2.0)
tests/        pytest suite, including differential tests of the Rust server against niisa_ref
benchmarks/   Latency and build benchmarks, with dated results
scripts/      Development helpers
docs/         Reference and design documents (read these first)
```

### Rules for code changes

- **Read `docs/` before changing the engine.** The cube storage, consolidation, and rules designs are deliberate. Do not "simplify" them without discussion.
- **niisa_ref is the specification.** The Rust server must return the same response as the Python reference for every call. Change both together and extend the differential tests.
- **Correctness over speed.** Every change to consolidation, rules, or storage needs tests that check exact numeric results, including edge cases: empty cells, zero weights, deep hierarchies, very sparse cubes, and values at the precision limits.
- **Determinism.** The same model and inputs must always produce identical outputs. No reliance on hash-map iteration order or wall-clock time in calculations.
- **Public interfaces are contracts.** Changes to MCP tools or CLI output need a docs update and, before 1.0, a note in the changelog.
- **Keep errors actionable.** New error paths need a stable error type, a clear problem and a suggestion.
- **Design docs stay private.** A design, proposal, draft or plan goes in `PRIVATE` in `scripts/public_scan.py`, never in `scripts/public_files.txt`; public pages describe what niisa does and never link to one. The scan refuses a public doc that reads as a design.
- **No enterprise code here.** Commercial-edition features do not go in this repository. If a change needs an extension point, add the extension point, not the feature.

### Licensing

- Add `SPDX-License-Identifier: AGPL-3.0-only` to the header of every new source file.
- Outside contributions are not accepted yet ([`CONTRIBUTING.md`](CONTRIBUTING.md)): do not open pull requests against this repository.
- Do not copy code from projects with incompatible licences (GPL, AGPL, SSPL, BSL, or unlicensed sources).
