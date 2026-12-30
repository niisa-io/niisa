# REST API

Every niisa tool is also a plain HTTP endpoint, for scripts, data pipelines and integration tools that do not speak MCP. It runs on the same server and port as MCP over HTTP ([running.md](running.md#mcp-over-http)), with the same tokens, rights, TLS and request rate.

```sh
niisa start ~/.local/niisa/models --http 127.0.0.1:8770
niisa token create --principal loader      # prints the token once
```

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
