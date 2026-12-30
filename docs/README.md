# niisa documentation

Everything niisa does, and where it is documented.

## Start here

| Document | For |
|---|---|
| [README](../README.md) | What niisa is; building and running it; `niisa init` and `niisa mcp-config` to get started |
| [AGENTS.md](../AGENTS.md) | Agents using niisa: the tools, the recommended workflow, building a model; and contributors |
| [The agent guide](../engine/src/guide/start.md) | What an agent reads first: the `guide` tool's topics (start, design, rules, performance, building, swarm, rights), as files |
| [tools.md](tools.md) | Every MCP tool and parameter (generated from the tool definitions) |
| [model-format.md](model-format.md) | Writing a model: every key of `model.json`, rules, data files |
| [sandboxes.md](sandboxes.md) | Saving changes: sandboxes, commits, conflicts, undo |
| [security-review-network.md](security-review-network.md) | The 0.1 review of the network path: defaults, threats and what stops them, known limits |
| [rest-api.md](rest-api.md) | The REST API: each tool at `POST /v1/tools/{tool}`, the OpenAPI description, the Python client |
| [running.md](running.md) | Running the server: start, stop, restart, status; MCP over HTTP (`--http`, tokens, TLS); safe mode; a broken model; systemd |
| [logging.md](logging.md) | The server log and the call log |
| [ui.md](ui.md) | Niisa Explorer: a read-only browser view for people, and how to start it |
| [control.md](control.md) | Niisa Control: the server's own page, there even when the server is not: status, Start, Stop, Restart, logs, start-up options |

## Features

### Models

| Feature | Where |
|---|---|
| Model document (`model.json`), format 1, strict keys with closest-match errors; format 0 still read | [model-format.md](model-format.md) |
| Dimensions: hierarchies as indented outlines, several hierarchies, a leaf in more than one, weights (`-` subtract, `~` zero, `*w` any number or fraction) | [model-format.md, Dimensions](model-format.md#dimensions) |
| Element types `fixed(n)`, `float`, `text`; descriptions, units, aliases | [model-format.md, Dimensions](model-format.md#dimensions) |
| Attributes (`alias`, `text`, `numeric`, `date`), stored as attribute cubes `#_<Dimension>`; a `display_alias` shown in explanations | [model-format.md, Attributes](model-format.md#attributes) |
| Subsets in stages (hierarchy, text, where, data, picklist, sort); standard subsets on every dimension | [model-format.md, Subsets](model-format.md#subsets) |
| Cubes, type dimensions, default types | [model-format.md, Cubes](model-format.md#cubes) |
| Rules: `for leaves`, `for totals`, `for all`; subset targets; references to other cubes; `+ - * /`, `min`, `max`, `abs`; names written as they are; cells and dependencies inferred, nothing to declare by hand | [model-format.md, Rules](model-format.md#rules) |
| Rule functions behind one registry: conditions (`if`, comparisons, `and`/`or`/`not`, `isempty`, `ifempty`), `round`, `^`, elements as values, `isleaf`, `level`, `isancestor`; `stet` and `input()` for cells people type; `allocate` (allocations that tie out); `avgleaves`, `countleaves`, `lastleaf`; attributes with `attr`; dates as day numbers (`date`, `days`, `overlap`); lookups of an element per cell (`attr`, text cells, `parent`, `prev`/`next`); targets listing elements. Every function: `list_functions` | [model-format.md, Rules](model-format.md#rules), [allocations.md](allocations.md) |
| Starting data files (`data/<Cube>.csv` or `.parquet`) | [model-format.md, Data files](model-format.md#data-files) |
| `niisa upgrade`: format 0 to format 1 | [model-format.md, Format 0](model-format.md#format-0) |
| Several models in one server (`niisa serve FOLDER --models`); `create_model`, `rename_model`, `copy_to_model`, `delete_model`, `restore_model`, `export_model`, `import_model` (model packages); every tool's `model` |  [AGENTS.md, Tools](../AGENTS.md#tools) |
| `niisa init`: an empty model to build up | [AGENTS.md, Build a model](../AGENTS.md#build-a-model) |
| Connecting agents: Claude Code, Claude Desktop, Cursor, the OpenAI Agents SDK, LangGraph | [integrations.md](integrations.md) |
| Many agents at once: running a swarm on one model | [swarms.md](swarms.md) |
| Reporting an issue: `report_issue` and `niisa report` write one ready to file, sending nothing | [reporting-issues.md](reporting-issues.md) |
| The sample company (`niisa init`): Hockey Stick Outfitters, sales, P&L and FX | [examples/hockey-stick](../examples/hockey-stick/) |
| Example model: three-entity P&L with FX | [examples/pnl-fx](../examples/pnl-fx/) |

### Reading and understanding numbers (MCP tools)

| Tool | Does | Where |
|---|---|---|
| `describe_model` | Cubes, dimensions, hierarchies, types, rules with descriptions, subsets, open sandboxes; one cube or dimension with `cube` or `dimension` | [AGENTS.md, Tools](../AGENTS.md#tools) |
| `copy_slice`: a slice's number inputs onto another, times a factor, `mode` set or add, in a sandbox or directly | [AGENTS.md, Tools](../AGENTS.md#tools) |
| `server_log`: the server's log for agents, and the Explorer's Logs tab, searchable by words; `activity`: who changed what, by model, cube and dimension (the Explorer's Activity tabs); safe mode, models that could not be opened, `niisa start`/`stop`/`restart`/`status` | [running.md](running.md), [logging.md](logging.md) |
| Who may do what: principals (`--principal`), the access store and its log, rights at model and cube level, tokens (`niisa token`, `niisa connect --token`), the admin tools `list_access`, `create_principal`, `create_token`, `revoke_token`, `grant` and `revoke` | [access.md](access.md) |
| `batch`: several calls in one, in order, stopping at the first refused; shared dimensions given once in `fixed` (and `spreads_same`) | [AGENTS.md, Recommended workflow](../AGENTS.md#recommended-workflow) |
| `search_elements` | Find elements by name or alias, with parents | [AGENTS.md](../AGENTS.md#tools) |
| `read_slice` | A bounded grid: rows (a parent, its leaves, or a subset, with `where`), optional columns, filter, `compare_with` (value, comparison, variance), `top`, `include_empty`, `limit` | [AGENTS.md](../AGENTS.md#tools) |
| `read_cells` | Up to 500 exact cells, leaves or totals | [AGENTS.md](../AGENTS.md#tools) |
| `explain_cell` | Why a cell has its value: its input, its rule with the formula in words and inputs, or the leaves summing to it; its history | [AGENTS.md](../AGENTS.md#tools) |
| `drill_through` | The input leaves under a cell, largest first | [AGENTS.md](../AGENTS.md#tools) |

Every tool's parameters: [tools.md](tools.md), generated from the definitions the server sends (`tools/list`), so it always matches the server.

### Changing numbers and structure

| Feature | Where |
|---|---|
| Sandboxes: `create_sandbox` (from the base, another sandbox, or a revert; referred to by id or by its name), `diff_sandbox`, `validate_sandbox`, `refresh_sandbox`, `commit_sandbox`, `discard_sandbox` | [sandboxes.md](sandboxes.md) |
| `write_cells`: leaves, modes `set`, `add`, `scale`; spreads onto totals (`proportional`, `equal`, `repeat`, `last_pattern`, `shape_from`), with a cap on new cells; atomic batches; `op_id` retries; direct writes without a sandbox | [AGENTS.md, Recommended workflow](../AGENTS.md#recommended-workflow), [sandboxes.md](sandboxes.md) |
| Conflicts: detection, refresh (sandbox wins), per-cell rules | [sandboxes.md, Conflicts](sandboxes.md#conflicts) |
| Undo a version (`revert_version`) | [sandboxes.md, Undo](sandboxes.md#undo) |
| History per cell (version, sandbox, op_id, old and new value, commit time) | [sandboxes.md](sandboxes.md), [logging.md, Audit times](logging.md#audit-times) |
| `save_subset`: create, replace, delete subsets in a sandbox, with `owner` and `scope` | [AGENTS.md, Tools](../AGENTS.md#tools), [sandboxes.md](sandboxes.md) |
| `save_grant`: give or take away a role's right on an element or shared subset, in a sandbox | [model-format.md, Grants](model-format.md#grants) |
| `save_rights`: give or take away a role's rights rule on a cube or slice, in a sandbox | [model-format.md, Rights rules](model-format.md#rights-rules) |
| `check_rights`: each role's right per element, as its grants work out | [model-format.md, Grants](model-format.md#grants) |
| `save_rule`: add, replace, move, delete rules in a sandbox; `set_metadata`: descriptions, units, aliases, settings | [AGENTS.md, Tools](../AGENTS.md#tools), [tools.md](tools.md) |
| `add_elements`, `add_dimension`, `add_attribute`, `add_cube`: additions in a sandbox; `restructure_cube`: a cube's dimensions (`add`, `remove`, `order`); `rename`: an element, dimension, cube or attribute, everything that names it following; `move_element`: to another parent, reweighted, shared or taken out; `delete_element`, `delete_cube`, `delete_dimension`, `delete_attribute`; `save_link`, `delete_link`; `list_functions`; `load_dimension` (a dimension and its attribute values from a file); `set_metadata` `default` and `display_alias`; `apply_model_document`: a whole document as those changes; `undo_structure`; `describe_model` with `document: true` | [sandboxes.md](sandboxes.md), [tools.md](tools.md) |
| `load_data`: files from the import folder (CSV with comma, semicolon or tab; Parquet), checked like write_cells and committed in one step; modes `set` and `add`, `clear` a slice, `round`, `skip_refused`, `dry_run`, `op_id`; `niisa load` from the command line | [loading.md](loading.md) |
| `load_cube`: a new cube and its data from one file whose columns name existing dimensions (a cube export), checked against the new cube first (`dry_run`), then committed; the Explorer's Import a new cube | [loading.md](loading.md) |
| Changing `model.json` after committing data (additive changes keep commits; `niisa model` writes the current model out) | [model-format.md](model-format.md#changing-a-model-after-committing-data) |

### Running niisa

| Feature | Where |
|---|---|
| Commands: `compile`, `model`, `init`, `upgrade`, `serve`, `load`, `dump`, `export`, `checkpoint`, `info` (and testing commands) | `niisa --help`, [README](../README.md) |
| MCP server on stdio | [AGENTS.md, Pick an interface](../AGENTS.md#pick-an-interface) |
| Durability: commit log flushed before every answer, checkpoints, recovery after a crash | [sandboxes.md, What a commit does](sandboxes.md#what-a-commit-does) |
| Clean stop on SIGTERM, SIGINT, SIGHUP | [logging.md, Stopping the server](logging.md#stopping-the-server) |
| Server log: JSON lines, levels, debug mode, rotation, crash evidence; call log | [logging.md](logging.md) |
| MCP over HTTP (`--http`, bearer tokens, TLS off loopback) | [running.md, MCP over HTTP](running.md#mcp-over-http), [access.md](access.md) |
| REST API (`POST /v1/tools/{tool}`, `GET /v1/openapi.json`) and the Python client | [rest-api.md](rest-api.md) |

## For contributors

| Document | Covers |
|---|---|
| [AGENTS.md, Part 2](../AGENTS.md#part-2-contributing-to-niisa) | Setup, tests, rules for code changes |
| [The reference site](../scripts/docs_site.py) | www.niisa.io/docs/: which pages it holds (`PAGES`), building it (`python3 scripts/docs_site.py --serve`) |
