# Building a model through tools

On a server holding a models folder, an agent can build a whole model without files. Read `guide` topic `design` first, and agree the design with the person.

## Steps

1. `create_model` with a name and a description.
2. `create_sandbox` on it, with a `name`. Every structure change below goes in this sandbox; none is live until the commit.
3. **Dimensions.** `add_dimension` with its hierarchies as an indented outline, two spaces a level:
   `{"name": "Month", "description": "...", "hierarchies": {"Months": ["FY26", "  Q1 FY26", "    Jul-25", "    Aug-25", ...]}}`.
   For hundreds of elements or more, put a table (element, parent, weight, type, attribute columns) in the import folder and call `load_dimension`.
4. **Attributes.** `add_attribute` (`kind`: `text`, `numeric`, `alias` or `date`), then set values with `load_dimension` or `write_cells` on the attribute cube.
5. **Cubes.** `add_cube` with its dimensions, `type_dimensions` and a description.
6. **Rules and links.** `save_rule`; `save_link` for a slice of another model's cube.
7. `validate_sandbox`, then `commit_sandbox`. The structure is now the model's.
8. **Data.** In a new sandbox, or straight from files: `load_data` with `dry_run: true` first, then for real. Files are CSV or Parquet in the import folder, one column per dimension and a `value` column; `load_cube` adds a new cube and loads it in one step.
9. **Check.** `read_slice` the main totals against the source's totals, and `explain_cell` a few rule results.

Several structure calls that do not depend on each other's answers go in one `batch`. `apply_model_document` applies a whole model document at once: take `describe_model`'s document, add to it, pass it back.

## After data is in

- Adding is cheap and keeps every commit: new elements, totals, attributes, cubes, rules.
- `rename`, `move_element`, `delete_element`, `restructure_cube` and the other deletes work in a sandbox and are checked against everything that uses the object. On a large model they take longer; do them together in one sandbox.
- `export` writes a cube, dimension, attributes or rules as CSV, in the shapes `load_data` and `load_dimension` read back.
- A load that should run on a schedule, from a pipeline rather than an agent, calls the same tools over the REST API (`POST /v1/tools/load_data`, or the Python client's `load` and `write`), with a token of its own that may write only that model.

## Common mistakes

- Writing totals: write leaves, or spread onto a total with `spread`.
- Guessing element names: `search_elements`.
- Loading through the conversation: files and `load_data`.
- A cube with every dimension: one cube per grain (topic `design`).
