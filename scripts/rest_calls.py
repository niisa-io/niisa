# SPDX-License-Identifier: AGPL-3.0-only
"""Every call of the REST API for docs/rest-api.md: what each tool does, in a line, and an example
body. scripts/tools_doc.py writes them into the page and refuses a tool that is missing here or a
body its schema does not take; tests/test_rest_calls.py sends every body to a server, in this order,
on the sample model Hockey Stick."""

from __future__ import annotations

M = "Hockey Stick"
S = {"model": M, "sandbox": "plan"}
UNITS = {"Entity": "Hockey Stick AU", "Product": "Run Rate 30L", "Channel": "Online", "Time": "Mar-27", "Version": "Forecast",
         "Sales Measure": "Units"}

# tool: (what it does, example body)
CALLS: dict[str, tuple[str, dict]] = {
    "guide": ("How to use niisa well, by topic", {"topic": "start"}),
    # models
    "create_model": ("Create an empty model", {"name": "Planning", "description": "Next year's plan"}),
    "rename_model": ("Rename a model", {"model": "Planning", "name": "Plan 2027"}),
    "copy_to_model": ("Copy a dimension or cube into another model, in a new sandbox there", {"model": M, "to_model": "Plan 2027", "dimension": "Product"}),
    "delete_model": ("Move a model to the trash", {"model": "Plan 2027"}),
    "restore_model": ("Bring a model back from the trash", {"model": "Plan 2027"}),
    "export_model": ("Write a model as a package file, in the server's `packages` folder", {"model": M, "file": "hockey-stick.niisa.tar.gz"}),
    "import_model": ("Make a model from a package file in that folder", {"file": "hockey-stick.niisa.tar.gz", "name": "Hockey Stick Copy"}),
    # finding your way
    "describe_model": ("List the models (no `model`), or describe one: cubes, dimensions, hierarchies, attributes, subsets, rules, open sandboxes",
                       {"model": M, "dimension": "Product"}),
    "search_elements": ("Find elements by name or alias", {"model": M, "dimension": "Product", "query": "tent"}),
    "list_functions": ("The functions and operators rules can use", {"model": M}),
    # reading
    "read_slice": ("A grid: one dimension on rows, optionally one on columns, the rest fixed",
                   {"model": M, "cube": "Sales", "rows": {"dimension": "Product", "parent": "Tents"}, "columns": {"dimension": "Version", "subset": "#_All"},
                    "filter": {"Time": "FY27", "Sales Measure": "Units"}}),
    "read_cells": ("Up to 500 cells, by name", {"model": M, "cube": "Sales", "cells": [{"Product": "Tents", "Time": "FY27", "Version": "Budget", "Sales Measure": "Units"}]}),
    # understanding a number
    "explain_cell": ("Why a cell has its value: input, rule or total, and its history",
                     {"model": M, "cube": "Sales", "cell": {"Product": "Tents", "Time": "FY27", "Version": "Budget", "Sales Measure": "Gross Margin"}}),
    "drill_through": ("The input cells under a total, largest first",
                      {"model": M, "cube": "Sales", "cell": {"Product": "Tents", "Time": "FY27", "Version": "Budget", "Sales Measure": "Units"}, "limit": 10}),
    # sandboxes and writing
    "create_sandbox": ("Open a sandbox; also undoes a commit (`revert_version`) or goes back to a version (`restore_version`)", {"model": M, "name": "plan"}),
    "write_cells": ("Write cells, or spread a value over a total; without `sandbox` it commits at once",
                    {**S, "cube": "Sales", "cells": [{"cell": UNITS, "value": "120"}], "op_id": "units-mar-27"}),
    "diff_sandbox": ("What a sandbox changed", dict(S)),
    "refresh_sandbox": ("Bring a sandbox up to the latest version, keeping its writes", dict(S)),
    "validate_sandbox": ("Check a sandbox without committing it", dict(S)),
    "commit_sandbox": ("Make a sandbox's changes the model's next version", dict(S)),
    "discard_sandbox": ("Drop a sandbox and its changes", dict(S)),
    # loading, copying and exporting
    "load_data": ("Load cells from CSV or Parquet files in the import folder, and commit them", {"model": M, "cube": "Sales", "file": "sales.csv", "dry_run": True}),
    "load_cube": ("Add a cube and load its data from files in the import folder", {"model": M, "cube": "Stock", "file": "stock.csv", "dry_run": True}),
    "copy_slice": ("Copy one slice's inputs onto another, optionally by a factor",
                   {**S, "cube": "Sales", "source": {"Version": "Budget"}, "target": {"Version": "Forecast"}, "filter": {"Time": "Jun-27", "Sales Measure": "Units"}, "factor": "1.05"}),
    "export": ("A cube's cells, a dimension's hierarchy, its attribute values or a cube's rules, as CSV", {"model": M, "what": "dimension", "name": "Product"}),
    # several calls in one
    "batch": ("Up to 25 calls in one request, in order",
              {"model": M, "calls": [{"tool": "describe_model", "arguments": {"dimension": "Product"}}, {"tool": "export", "arguments": {"what": "attributes", "name": "Product"}}]}),
    # the server and its history
    "server_log": ("The server's log, newest first", {"level": "warn", "limit": 20}),
    "activity": ("Who changed what in a model, newest first", {"model": M, "cube": "Sales", "limit": 20}),
    "report_issue": ("Write a ready-to-file issue about niisa, on the server; nothing is sent", {"model": M, "summary": "A total looks wrong after a load"}),
    # access
    "list_access": ("Principals, roles, grants and tokens (never a token itself)", {}),
    "create_principal": ("Add or change a principal, or remove one (`remove`)", {"name": "reports", "roles": ["readers"], "kind": "agent"}),
    "create_token": ("Make a token for a principal, shown once", {"principal": "reports", "models": [M], "ceiling": "read", "expires": "30d"}),
    "revoke_token": ("Revoke a token by its id (`list_access` gives it)", {"id": "TOKEN_ID"}),
    "grant": ("Give a role a right on a model or cube", {"role": "readers", "model": M, "right": "read"}),
    "revoke": ("Take a role's grant away", {"role": "readers", "model": M}),
    # structure
    "save_subset": ("Save, replace or delete a named subset", {**S, "dimension": "Product", "name": "New Products", "definition": {"where": {"Status": "New"}}}),
    "save_grant": ("Give a role a right on an element, subset, attribute or dimension", {**S, "dimension": "Entity", "role": "readers", "element": "Hockey Stick UK", "right": "read"}),
    "save_rights": ("Give a role a rights rule on a cube, or on a slice of it", {**S, "cube": "Sales", "role": "readers", "rule": "\"read\""}),
    "check_rights": ("What roles may do with a dimension's elements", {**S, "dimension": "Entity", "roles": ["readers"]}),
    "save_rule": ("Add, replace, move or delete a rule", {**S, "cube": "Sales", "rule": "rule sales_gm for all: [Gross Margin] = [Revenue] - [COGS]"}),
    "set_metadata": ("Change descriptions, types, formats, defaults, aliases and settings", {**S, "dimension": "Product", "description": "What we sell"}),
    "add_elements": ("Add elements to a dimension", {**S, "dimension": "Product", "under": "Tents", "elements": ["Best Case Tarp"]}),
    "add_dimension": ("Add a dimension", {**S, "dimension": {"name": "Region", "description": "Where we sell", "hierarchies": {"Regions": ["All Regions", "  North", "  South"]}}}),
    "add_attribute": ("Add an attribute to a dimension", {**S, "dimension": "Product", "name": "Colour", "kind": "text"}),
    "add_cube": ("Add an empty cube", {**S, "cube": {"name": "Headcount", "description": "People by entity and month", "dimensions": ["Entity", "Time", "Version"]}}),
    "restructure_cube": ("Add, remove or reorder a cube's dimensions", {**S, "cube": "Headcount", "steps": [{"add": "Region", "at": "North"}]}),
    "rename": ("Rename an element, dimension, cube or attribute", {**S, "kind": "element", "dimension": "Product", "from": "Best Case Tarp", "to": "Worst Case Tarp"}),
    "move_element": ("Move an element to another parent, or change its weight", {**S, "dimension": "Product", "element": "Worst Case Tarp", "from": "Tents", "to": "Packs"}),
    "delete_element": ("Delete an element", {**S, "dimension": "Product", "element": "Worst Case Tarp"}),
    "delete_cube": ("Delete a cube", {**S, "cube": "Headcount"}),
    "delete_dimension": ("Delete a dimension no cube uses", {**S, "dimension": "Region"}),
    "delete_attribute": ("Delete an attribute", {**S, "dimension": "Product", "attribute": "Colour"}),
    "save_link": ("Add or replace a link: a read-only cube holding a slice of another model's cube",
                  {**S, "link": {"name": "Copy FX", "model": "Hockey Stick Copy", "cube": "FX", "pins": {},
                                 "map": {"Currency": "Currency", "Time": "Time", "Version": "Version", "FX Measure": "FX Measure"}}}),
    "delete_link": ("Delete a link", {**S, "link": "Copy FX"}),
    "load_dimension": ("Load elements, parents, weights, types and attribute values, from rows or a file",
                       {**S, "dimension": "Product", "rows": [{"element": "Upside Umbrella", "parent": "Apparel", "weight": "1", "Status": "New"}]}),
    "apply_model_document": ("Make a sandbox's structure a whole model document (from `describe_model` with `document: true`)", {**S, "document": {"format": 1}}),
    "undo_structure": ("Take back a sandbox's latest structure changes", {**S, "steps": 1}),
}
