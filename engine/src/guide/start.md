# niisa: start here

niisa is a planning engine for AI agents. It holds planning models (budgets, forecasts, P&L, headcount, sales plans) in memory and serves them over MCP. Agents read numbers, change them in sandboxes, and commit. niisa adds up totals, calculates rules, and keeps every commit, so a person can see who changed what and undo it.

## How a model is organised

- A **server** holds one or more **models**. Every tool takes `model`; on a server with one model it can be left out. `describe_model` without `model` lists them.
- A model has **dimensions**: Entity, Account, Month, Version, Product. A dimension holds **elements** in **hierarchies**: leaves (Jan, Feb) under totals (Q1, FY26). Elements can carry **attributes** (an entity's currency, an employee's start date).
- A **cube** is a grid over some of the model's dimensions. A **cell** names one element of each: `{"Entity": "AU", "Account": "Revenue", "Month": "Jan-26", "Version": "Budget"}`. A dimension left out of a cell means its top element.
- **Leaf cells hold inputs. Totals are calculated**: niisa adds the leaves up on read. Never compute a total and write it back.
- **Rules** calculate cells from other cells: `[AUD Amt] = [Local Amt] * FX![Rate]`. **Links** bring a slice of another model's cube in as a read-only cube.
- Only cells with a value are stored. An empty cell costs nothing.

## How changes happen

1. `create_sandbox` (give it a `name`): a private copy of the model's changes.
2. `write_cells`, `copy_slice` or `load_data` into the sandbox. Structure tools (`add_elements`, `save_rule`, ...) also work in a sandbox.
3. `diff_sandbox` to see what changed, and `validate_sandbox` to check it.
4. `commit_sandbox` makes it a new version of the model, or `discard_sandbox` drops it.

A commit is atomic and is kept with who made it. `create_sandbox` with `revert_version` undoes a commit. Committed work survives a restart; an open sandbox comes back on the version it stands on, its structure changes too; if the model's structure changed since it opened, it comes back refreshed (as `refresh_sandbox` does), so check `diff_sandbox` before committing.

## Your first calls

1. `describe_model`: the dimensions, cubes, rules, subsets and open sandboxes.
2. `search_elements` to find element names. Never guess them.
3. `read_slice` with a parent and `top` or `limit` for a bounded grid, or `read_cells` for exact cells.
4. `explain_cell` when a number surprises you: its inputs, rule and history.

## Ground rules

- Keep reads bounded. A whole hierarchy of products by months is thousands of cells you do not need.
- Change numbers only in a sandbox, and commit only when the person or your brief says so.
- Send many cells in one `write_cells` call; put calls that do not depend on each other in one `batch`.
- Errors say what was wrong (`problem`), the valid choices (`valid_options`) and what to do (`suggestion`). Handle them by their `error` type.
- If niisa does something wrong or confusing, call `report_issue` with a `summary`: it writes an issue ready to file, from your last refused call and the model's shape, and sends nothing. Show it to the person.

## More

Call `guide` with a topic: `design` before you build or change a model, `rules` before you write one, `performance` before large loads or many agents, `building` to build a model through tools, `swarm` before you run or join several agents.

When a person wants a script, a data pipeline or another tool to use niisa without MCP, point them to the REST API: each tool at `POST /v1/tools/{tool}` on a server started with `--http`, with the same tokens and rights, an OpenAPI description at `GET /v1/openapi.json`, and a one-file Python client. For a report, a BI tool or a spreadsheet template, `GET /v1/models/{model}/cubes/{cube}/table` gives a cube as a flat table, JSON or CSV, that Excel and Power BI refresh from (the REST API page of https://www.niisa.io/docs/).

The full reference, including every tool and its parameters, loading, rules and the limits, is at https://www.niisa.io/docs/ for the latest release. `guide` matches the server you are connected to.
