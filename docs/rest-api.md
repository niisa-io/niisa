# REST API

Every niisa tool is also a plain HTTP endpoint, for scripts, data pipelines and integration tools that do not speak MCP. It runs on the same server and port as MCP over HTTP ([running.md](running.md#mcp-over-http)), with the same tokens, rights, TLS and request rate.

```sh
niisa start ~/.local/niisa/models --http 127.0.0.1:8770
niisa token create --principal loader      # prints the token once
```

## The routes

| Route | What it does |
|---|---|
| `POST /v1/tools/{tool}` | Runs one tool: reads, writes, loads, structure, access. [Every call](#every-call) lists them all |
| `GET /v1/models/{model}/cubes/{cube}/table` | A cube's cells, or a dimension's attributes, as a flat table in JSON or CSV: [Tables for report tools](#tables-for-report-tools) |
| `GET /v1/openapi.json` | The OpenAPI 3.1 description of the calls this token may make |

Reading a model's structure: [Dimensions, hierarchies and attributes](#dimensions-hierarchies-and-attributes).

## Calls

`POST /v1/tools/{tool}` runs one tool. The body is the tool's arguments as one JSON object (an empty body is no arguments); the answer is the tool's answer, the same JSON an MCP client gets. Every request carries `Authorization: Bearer <token>`.

```sh
curl -s http://127.0.0.1:8770/v1/tools/read_cells \
  -H "Authorization: Bearer $NIISA_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "Sales", "cube": "Sales", "cells": [{"Product": "P1", "Month": "Jan"}]}'
```

The tools, their arguments and their answers are those in [tools.md](tools.md). Writes work as over MCP: open a sandbox with `create_sandbox`, write into it, and commit it with `commit_sandbox`, each a request of its own. A sandbox opened with a token belongs to that token's session in later requests. Give writes you may retry an `op_id`: niisa applies one op_id once.

`GET /v1/openapi.json` is an OpenAPI 3.1 description of every tool the token may call, made from the same list MCP's `tools/list` gives, so it always matches the server. Code generators and API tools can read it (they send the bearer token too).

## Tables for report tools

`GET /v1/models/{model}/cubes/{cube}/table` gives a cube's cells as a flat table, for reporting and BI tools, spreadsheets and templates that want rows and columns rather than tool calls. It reads like `read_slice`, under the same token's rights:

| Parameter | Meaning |
|---|---|
| `rows` (required) | The dimension on rows; `rows.parent`, `rows.leaves=true` or `rows.subset` choose which elements |
| `columns` | A dimension on columns (up to 20 elements); `columns.parent`, `columns.leaves`, `columns.subset` |
| `filter.<dimension>` | The element of each other dimension; a dimension left out is at its top element |
| `shape` | `long` (default): one record per cell, every dimension named, then `value`. `wide`: one record per row, a field per column |
| `format` | `json` (default) or `csv` |
| `limit`, `offset` | Rows a page (up to 200) and rows to skip |
| `include_empty`, `formatted`, `locale`, `sandbox` | As `read_slice` takes them; `formatted` adds each value's display `text` |

```sh
curl -s "http://127.0.0.1:8770/v1/models/Sales/cubes/Sales/table?rows=Product&rows.parent=Bikes&columns=Month&filter.Version=Budget&format=csv" \
  -H "Authorization: Bearer $NIISA_TOKEN"
```

JSON comes back as `{"columns": [...], "data": [{...}, ...], "total_rows": N, "next": "...", "notes": [...]}`; `next` is the path of the next page, or null on the last. CSV has the same columns as a header row, with `X-Total-Rows` and, when there are more rows, a `Link: <...>; rel="next"` header. Long tables leave out empty cells unless `include_empty=true`. Cells the token may not read are left out (wide: blank), and `notes` counts them.

**Excel and Power BI** read it with Power Query (Get Data, From Web, Advanced): the URL above with `format=csv`, and the header `Authorization` set to `Bearer niisa_pat_...`. Refreshing the query or the template reads the numbers again. Give the report its own token, read only and narrowed to the models it shows (`niisa token create --principal reports --only-models Sales --read-only`).

## Dimensions, hierarchies and attributes

| To read | Call |
|---|---|
| The models | `describe_model` with an empty body |
| A model's dimensions, with each one's hierarchies, attributes and subsets | `describe_model` with `model` |
| One dimension, with its outline up to 500 elements | `describe_model` with `model` and `dimension` |
| A whole hierarchy, as parent and child rows | `export` with `what: "dimension"` |
| Every attribute value, one a row | `export` with `what: "attributes"` |
| Attributes as a table, a column each | the table route on the cube `#_<Dimension>` |
| An element by part of its name or alias | `search_elements` |

**The hierarchy.** `export` answers in JSON, with the CSV text in `content`:

```sh
curl -s http://127.0.0.1:8770/v1/tools/export \
  -H "Authorization: Bearer $NIISA_TOKEN" -H "Content-Type: application/json" \
  -d '{"model": "Hockey Stick", "what": "dimension", "name": "Product"}'
```

```csv
element,parent,weight,type
All Products,,,total
Tents,All Products,1,total
Stretch Target 2P,Tents,1,numeric
```

There is a row for each parent an element has, so an element in two hierarchies comes twice, and an element at the top has no parent. The rows do not name the hierarchy: `describe_model` gives each named hierarchy's top element. `type` is `total`, `numeric`, or the element's own cell type.

**The attributes.** A dimension's attributes are cells of the cube `#_<Dimension>`, over the dimension and `#_<Dimension>_` (one element per attribute), so the table route reads them. Write `#` as `%23` in a URL:

```sh
curl -s "http://127.0.0.1:8770/v1/models/Hockey%20Stick/cubes/%23_Product/table?rows=Product&rows.subset=%23_All&columns=%23_Product_&shape=wide&format=csv" \
  -H "Authorization: Bearer $NIISA_TOKEN"
```

```csv
Product,Code,Short Name,Category,Unit Cost,List Price,Launch Month,Status,Description
All Products,PRD,All,,,,,,
Tents,CAT-T,Tents,,,,,,
```

`rows.subset=%23_All` is every element and `%23_Leaves` only the leaves. Elements with no attribute values are left out unless `include_empty=true`. Follow `next` for the next page.

**Limits.** `export` returns up to 10,000 rows. Past that it needs `file`, which writes the CSV to the model's [import folder](loading.md#the-import-folder) on the server; the REST API does not download it. The table has up to 20 columns, so read a dimension with more attributes through `export`. A token sees only the elements and attributes its rights allow.

## Every call

Every tool, with an example body for the sample model Hockey Stick. The name links to all its arguments. `model` can be left out where the server has one model. *Needs* is the right the token must have ([access.md](access.md)): `server` is a server admin. `GET /v1/openapi.json` lists only the calls your own token may make.

A dimension with no totals, such as Version, has no top element to list from: give its axis `subset: "#_All"`, as `read_slice` does below.

Structure calls and writes go into a sandbox: `create_sandbox` first (here named `plan`), `commit_sandbox` last. Files are read from and written to folders on the server; the REST API does not upload or download them.

<!-- calls: generated by scripts/tools_doc.py from scripts/rest_calls.py -->

### Start here

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`guide`](tools.md#guide) | How to use niisa well, by topic | `anyone` |

```http
POST /v1/tools/guide
{"topic": "start"}
```

### Models

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`create_model`](tools.md#create_model) | Create an empty model | `server` |
| [`rename_model`](tools.md#rename_model) | Rename a model | `server` |
| [`copy_to_model`](tools.md#copy_to_model) | Copy a dimension or cube into another model, in a new sandbox there | `admin` |
| [`delete_model`](tools.md#delete_model) | Move a model to the trash | `server` |
| [`restore_model`](tools.md#restore_model) | Bring a model back from the trash | `server` |
| [`export_model`](tools.md#export_model) | Write a model as a package file, in the server's `packages` folder | `admin` |
| [`import_model`](tools.md#import_model) | Make a model from a package file in that folder | `server` |

```http
POST /v1/tools/create_model
{"name": "Planning", "description": "Next year's plan"}

POST /v1/tools/rename_model
{"model": "Planning", "name": "Plan 2027"}

POST /v1/tools/copy_to_model
{"model": "Hockey Stick", "to_model": "Plan 2027", "dimension": "Product"}

POST /v1/tools/delete_model
{"model": "Plan 2027"}

POST /v1/tools/restore_model
{"model": "Plan 2027"}

POST /v1/tools/export_model
{"model": "Hockey Stick", "file": "hockey-stick.niisa.tar.gz"}

POST /v1/tools/import_model
{"file": "hockey-stick.niisa.tar.gz", "name": "Hockey Stick Copy"}
```

### Finding your way

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`describe_model`](tools.md#describe_model) | List the models (no `model`), or describe one: cubes, dimensions, hierarchies, attributes, subsets, rules, open sandboxes | `read` |
| [`search_elements`](tools.md#search_elements) | Find elements by name or alias | `read` |
| [`list_functions`](tools.md#list_functions) | The functions and operators rules can use | `read` |

```http
POST /v1/tools/describe_model
{"model": "Hockey Stick", "dimension": "Product"}

POST /v1/tools/search_elements
{"model": "Hockey Stick", "dimension": "Product", "query": "tent"}

POST /v1/tools/list_functions
{"model": "Hockey Stick"}
```

### Reading

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`read_slice`](tools.md#read_slice) | A grid: one dimension on rows, optionally one on columns, the rest fixed | `read` |
| [`read_cells`](tools.md#read_cells) | Up to 500 cells, by name | `read` |

```http
POST /v1/tools/read_slice
{"model": "Hockey Stick", "cube": "Sales", "rows": {"dimension": "Product", "parent": "Tents"}, "columns": {"dimension": "Version", "subset": "#_All"}, "filter": {"Time": "FY27", "Sales Measure": "Units"}}

POST /v1/tools/read_cells
{"model": "Hockey Stick", "cube": "Sales", "cells": [{"Product": "Tents", "Time": "FY27", "Version": "Budget", "Sales Measure": "Units"}]}
```

### Understanding a number

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`explain_cell`](tools.md#explain_cell) | Why a cell has its value: input, rule or total, and its history | `read` |
| [`drill_through`](tools.md#drill_through) | The input cells under a total, largest first | `read` |

```http
POST /v1/tools/explain_cell
{"model": "Hockey Stick", "cube": "Sales", "cell": {"Product": "Tents", "Time": "FY27", "Version": "Budget", "Sales Measure": "Gross Margin"}}

POST /v1/tools/drill_through
{"model": "Hockey Stick", "cube": "Sales", "cell": {"Product": "Tents", "Time": "FY27", "Version": "Budget", "Sales Measure": "Units"}, "limit": 10}
```

### Sandboxes and writing

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`create_sandbox`](tools.md#create_sandbox) | Open a sandbox; also undoes a commit (`revert_version`) or goes back to a version (`restore_version`) | `write` |
| [`write_cells`](tools.md#write_cells) | Write cells, or spread a value over a total; without `sandbox` it commits at once | `write` |
| [`diff_sandbox`](tools.md#diff_sandbox) | What a sandbox changed | `write` |
| [`refresh_sandbox`](tools.md#refresh_sandbox) | Bring a sandbox up to the latest version, keeping its writes | `write` |
| [`validate_sandbox`](tools.md#validate_sandbox) | Check a sandbox without committing it | `write` |
| [`commit_sandbox`](tools.md#commit_sandbox) | Make a sandbox's changes the model's next version | `write` |
| [`discard_sandbox`](tools.md#discard_sandbox) | Drop a sandbox and its changes | `write` |

```http
POST /v1/tools/create_sandbox
{"model": "Hockey Stick", "name": "plan"}

POST /v1/tools/write_cells
{"model": "Hockey Stick", "sandbox": "plan", "cube": "Sales", "cells": [{"cell": {"Entity": "Hockey Stick AU", "Product": "Run Rate 30L", "Channel": "Online", "Time": "Mar-27", "Version": "Forecast", "Sales Measure": "Units"}, "value": "120"}], "op_id": "units-mar-27"}

POST /v1/tools/diff_sandbox
{"model": "Hockey Stick", "sandbox": "plan"}

POST /v1/tools/refresh_sandbox
{"model": "Hockey Stick", "sandbox": "plan"}

POST /v1/tools/validate_sandbox
{"model": "Hockey Stick", "sandbox": "plan"}

POST /v1/tools/commit_sandbox
{"model": "Hockey Stick", "sandbox": "plan"}

POST /v1/tools/discard_sandbox
{"model": "Hockey Stick", "sandbox": "plan"}
```

### Loading, copying and exporting data

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`load_data`](tools.md#load_data) | Load cells from CSV or Parquet files in the import folder, and commit them | `write` |
| [`load_cube`](tools.md#load_cube) | Add a cube and load its data from files in the import folder | `admin` |
| [`copy_slice`](tools.md#copy_slice) | Copy one slice's inputs onto another, optionally by a factor | `write` |
| [`export`](tools.md#export) | A cube's cells, a dimension's hierarchy, its attribute values or a cube's rules, as CSV | `read` |

```http
POST /v1/tools/load_data
{"model": "Hockey Stick", "cube": "Sales", "file": "sales.csv", "dry_run": true}

POST /v1/tools/load_cube
{"model": "Hockey Stick", "cube": "Stock", "file": "stock.csv", "dry_run": true}

POST /v1/tools/copy_slice
{"model": "Hockey Stick", "sandbox": "plan", "cube": "Sales", "source": {"Version": "Budget"}, "target": {"Version": "Forecast"}, "filter": {"Time": "Jun-27", "Sales Measure": "Units"}, "factor": "1.05"}

POST /v1/tools/export
{"model": "Hockey Stick", "what": "dimension", "name": "Product"}
```

### Several calls in one

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`batch`](tools.md#batch) | Up to 25 calls in one request, in order | `read` |

```http
POST /v1/tools/batch
{"model": "Hockey Stick", "calls": [{"tool": "describe_model", "arguments": {"dimension": "Product"}}, {"tool": "export", "arguments": {"what": "attributes", "name": "Product"}}]}
```

### The server and its history

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`server_log`](tools.md#server_log) | The server's log, newest first | `server` |
| [`activity`](tools.md#activity) | Who changed what in a model, newest first | `read` |
| [`report_issue`](tools.md#report_issue) | Write a ready-to-file issue about niisa, on the server; nothing is sent | `read` |

```http
POST /v1/tools/server_log
{"level": "warn", "limit": 20}

POST /v1/tools/activity
{"model": "Hockey Stick", "cube": "Sales", "limit": 20}

POST /v1/tools/report_issue
{"model": "Hockey Stick", "summary": "A total looks wrong after a load"}
```

### Access (server admins)

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`list_access`](tools.md#list_access) | Principals, roles, grants and tokens (never a token itself) | `server` |
| [`create_principal`](tools.md#create_principal) | Add or change a principal, or remove one (`remove`) | `server` |
| [`create_token`](tools.md#create_token) | Make a token for a principal, shown once | `server` |
| [`revoke_token`](tools.md#revoke_token) | Revoke a token by its id (`list_access` gives it) | `server` |
| [`grant`](tools.md#grant) | Give a role a right on a model or cube | `server` |
| [`revoke`](tools.md#revoke) | Take a role's grant away | `server` |

```http
POST /v1/tools/list_access
{}

POST /v1/tools/create_principal
{"name": "reports", "roles": ["readers"], "kind": "agent"}

POST /v1/tools/create_token
{"principal": "reports", "models": ["Hockey Stick"], "ceiling": "read", "expires": "30d"}

POST /v1/tools/revoke_token
{"id": "TOKEN_ID"}

POST /v1/tools/grant
{"role": "readers", "model": "Hockey Stick", "right": "read"}

POST /v1/tools/revoke
{"role": "readers", "model": "Hockey Stick"}
```

### Structure

| `POST /v1/tools/...` | What it does | Needs |
|---|---|---|
| [`save_subset`](tools.md#save_subset) | Save, replace or delete a named subset | `admin` |
| [`save_grant`](tools.md#save_grant) | Give a role a right on an element, subset, attribute or dimension | `admin` |
| [`save_rights`](tools.md#save_rights) | Give a role a rights rule on a cube, or on a slice of it | `admin` |
| [`check_rights`](tools.md#check_rights) | What roles may do with a dimension's elements | `admin` |
| [`save_rule`](tools.md#save_rule) | Add, replace, move or delete a rule | `admin` |
| [`set_metadata`](tools.md#set_metadata) | Change descriptions, types, formats, defaults, aliases and settings | `admin` |
| [`add_elements`](tools.md#add_elements) | Add elements to a dimension | `admin` |
| [`add_dimension`](tools.md#add_dimension) | Add a dimension | `admin` |
| [`add_attribute`](tools.md#add_attribute) | Add an attribute to a dimension | `admin` |
| [`add_cube`](tools.md#add_cube) | Add an empty cube | `admin` |
| [`restructure_cube`](tools.md#restructure_cube) | Add, remove or reorder a cube's dimensions | `admin` |
| [`rename`](tools.md#rename) | Rename an element, dimension, cube or attribute | `admin` |
| [`move_element`](tools.md#move_element) | Move an element to another parent, or change its weight | `admin` |
| [`delete_element`](tools.md#delete_element) | Delete an element | `admin` |
| [`delete_cube`](tools.md#delete_cube) | Delete a cube | `admin` |
| [`delete_dimension`](tools.md#delete_dimension) | Delete a dimension no cube uses | `admin` |
| [`delete_attribute`](tools.md#delete_attribute) | Delete an attribute | `admin` |
| [`save_link`](tools.md#save_link) | Add or replace a link: a read-only cube holding a slice of another model's cube | `admin` |
| [`delete_link`](tools.md#delete_link) | Delete a link | `admin` |
| [`load_dimension`](tools.md#load_dimension) | Load elements, parents, weights, types and attribute values, from rows or a file | `admin` |
| [`apply_model_document`](tools.md#apply_model_document) | Make a sandbox's structure a whole model document (from `describe_model` with `document: true`) | `admin` |
| [`undo_structure`](tools.md#undo_structure) | Take back a sandbox's latest structure changes | `admin` |

```http
POST /v1/tools/save_subset
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "name": "New Products", "definition": {"where": {"Status": "New"}}}

POST /v1/tools/save_grant
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Entity", "role": "readers", "element": "Hockey Stick UK", "right": "read"}

POST /v1/tools/save_rights
{"model": "Hockey Stick", "sandbox": "plan", "cube": "Sales", "role": "readers", "rule": "\"read\""}

POST /v1/tools/check_rights
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Entity", "roles": ["readers"]}

POST /v1/tools/save_rule
{"model": "Hockey Stick", "sandbox": "plan", "cube": "Sales", "rule": "rule sales_gm for all: [Gross Margin] = [Revenue] - [COGS]"}

POST /v1/tools/set_metadata
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "description": "What we sell"}

POST /v1/tools/add_elements
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "under": "Tents", "elements": ["Best Case Tarp"]}

POST /v1/tools/add_dimension
{"model": "Hockey Stick", "sandbox": "plan", "dimension": {"name": "Region", "description": "Where we sell", "hierarchies": {"Regions": ["All Regions", "  North", "  South"]}}}

POST /v1/tools/add_attribute
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "name": "Colour", "kind": "text"}

POST /v1/tools/add_cube
{"model": "Hockey Stick", "sandbox": "plan", "cube": {"name": "Headcount", "description": "People by entity and month", "dimensions": ["Entity", "Time", "Version"]}}

POST /v1/tools/restructure_cube
{"model": "Hockey Stick", "sandbox": "plan", "cube": "Headcount", "steps": [{"add": "Region", "at": "North"}]}

POST /v1/tools/rename
{"model": "Hockey Stick", "sandbox": "plan", "kind": "element", "dimension": "Product", "from": "Best Case Tarp", "to": "Worst Case Tarp"}

POST /v1/tools/move_element
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "element": "Worst Case Tarp", "from": "Tents", "to": "Packs"}

POST /v1/tools/delete_element
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "element": "Worst Case Tarp"}

POST /v1/tools/delete_cube
{"model": "Hockey Stick", "sandbox": "plan", "cube": "Headcount"}

POST /v1/tools/delete_dimension
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Region"}

POST /v1/tools/delete_attribute
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "attribute": "Colour"}

POST /v1/tools/save_link
{"model": "Hockey Stick", "sandbox": "plan", "link": {"name": "Copy FX", "model": "Hockey Stick Copy", "cube": "FX", "pins": {}, "map": {"Currency": "Currency", "Time": "Time", "Version": "Version", "FX Measure": "FX Measure"}}}

POST /v1/tools/delete_link
{"model": "Hockey Stick", "sandbox": "plan", "link": "Copy FX"}

POST /v1/tools/load_dimension
{"model": "Hockey Stick", "sandbox": "plan", "dimension": "Product", "rows": [{"element": "Upside Umbrella", "parent": "Apparel", "weight": "1", "Status": "New"}]}

POST /v1/tools/apply_model_document
{"model": "Hockey Stick", "sandbox": "plan", "document": {"format": 1}}

POST /v1/tools/undo_structure
{"model": "Hockey Stick", "sandbox": "plan", "steps": 1}
```

<!-- end of calls -->

## Answers and errors

| Status | When | Body |
|---|---|---|
| 200 | The tool ran | Its answer |
| 400 | niisa refused the call: an unknown element, a wrong argument, a conflict; nothing changed | `error`, `problem`, `valid_options`, `suggestion`, as the tool gives them |
| 401 | No token, or one that is not valid | `{"error": "Unauthorized."}` |
| 403 | The token's principal lacks the right (`AccessDenied`) | as 400 |
| 404 | No such tool or path | `error`, `problem` |
| 405, 415 | Wrong method (`GET` for the description and tables, `POST` for tools), or a body that is not JSON | `error` |
| 429 | Over the token's requests a minute (`--http-rate`); `Retry-After` says when to try again | `error` |
| 500, 503 | The server's own trouble, or a model still opening | as 400 |

A model, cube or element the token may not read is unknown to it, as over MCP: the answer is the 400 a misspelt name gets.

## Python client

[clients/python/niisa_client.py](https://github.com/niisa-io/niisa/blob/main/clients/python/niisa_client.py) is one file using Python's standard library only (Apache 2.0, like the examples): copy it into your project.

```python
from niisa_client import Client, NiisaError

niisa = Client("http://127.0.0.1:8770", token="niisa_pat_...")
print(niisa.models())
niisa.call("describe_model", model="Sales")              # any tool, by name

# write cells as one new version: a sandbox of its own, committed, or discarded on a refusal
niisa.write("Sales", "Sales", [{"cell": {"Product": "P1", "Month": "Jan"}, "value": "12"}])
niisa.read_cells("Sales", "Sales", [{"Product": "P1", "Month": "Jan"}])
niisa.read_slice("Sales", "Sales", rows={"dimension": "Product"}, columns={"dimension": "Month"})
niisa.load("Sales", file="sales.csv", cube="Sales", dry_run=True)   # load_data from the import folder

try:
    niisa.call("read_cells", model="Sales", cube="Sales", cells=[{"Month": "Jnu"}])
except NiisaError as e:
    print(e.status, e.problem, e.valid_options)
```

`table` reads every page of the table above into a list of records (`niisa.table("Sales", "Sales", rows="Product", columns="Month", filter={"Version": "Budget"})`). `write` sends at most 1,000 cells a request (as `write_cells` takes them) and commits once; `load` and `load_dimension` take the tools' own arguments. The client waits and tries again on 429 and 503.
