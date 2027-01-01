# SPDX-License-Identifier: AGPL-3.0-only
"""MCP server over stdio for the Stage 1 agent API (python -m niisa_ref serve DIR).

A minimal implementation of the protocol's tool surface (initialize, ping, tools/list,
tools/call), newline-delimited JSON-RPC 2.0 on stdin and stdout, so the project keeps its
Python 3.9 floor; the official SDK needs 3.10. Logs go to stderr.

Tool results are the API's JSON response as text. API errors come back as tool results with
isError set and the error's problem, valid options and suggestion, so the agent can correct
itself; protocol errors (unknown method or tool) are JSON-RPC errors.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import IO, Callable, Dict, List, Optional, Tuple

from .api import SPREAD_METHODS, WRITE_MODES, Api, ApiError, _cube_names, _out
from .data import load_model_dir
from .errors import NiisaError
from .loading import safe_name
from . import access as acc
from .grants import ADMIN_KEY, PRINCIPAL, PRINCIPAL_KEY, VIEWER, VIEWER_KEY
from .model import Model, attribute_cube_name, normalise

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
SERVER_INFO = {"name": "niisa", "version": "0.2.2", "websiteUrl": "https://www.niisa.io/docs/"}  # websiteUrl: MCP 2025-11-25

INSTRUCTIONS = (
    "niisa is a planning engine for AI agents: multidimensional models (cubes of cells over dimensions with hierarchies "
    "and rules) that agents read, change in sandboxes and commit. New here: call guide first (no topic). Before building or "
    "changing a model call guide with topic design (and rules, building); before large loads, performance; before working "
    "with other agents, swarm; where rights may limit you or to set them, rights. Then describe_model. Cells are {dimension: element}; dimensions left out default to their top element. "
    "Read with read_slice (a bounded grid) or read_cells (exact cells). Change numbers only inside a sandbox: "
    "create_sandbox, write_cells (spreads can follow another slice's shape with shape_from, and mode 'add' adds on top), "
    "diff_sandbox, commit_sandbox (validates itself). Roll back a commit with create_sandbox revert_version. "
    "Use explain_cell to see why a cell has its value. Prefer one write_cells call with a spread over many single-cell writes, "
    "and batch for several calls in one. In lists of cells, the dimensions every cell shares are given once, in fixed. "
    "A server can hold several models: every tool takes model (by default the only one); describe_model without model lists them, "
    "and create_model makes one. Structure tools (save_subset, save_rule, set_metadata, add_*, apply_model_document, undo_structure) "
    "work in a sandbox; commit_sandbox makes their changes part of the model. write_cells and copy_slice without sandbox write and "
    "commit in one step. op_id, where a tool takes one, makes a retry safe. Rights may hide models, cubes, dimensions, attributes and "
    "elements (they answer as unknown) and limit cells: {\"access\": \"none\"} is a cell you may not read, access read or read_only one you may not write. "
    "For scripts and tools that do not speak MCP, the same tools answer at POST /v1/tools/{tool} on a server started with --http "
    "(same tokens and rights; OpenAPI at /v1/openapi.json)."
)

CELL = {"type": "object"}  # {dimension: element}, as the instructions say
AXIS = {
    "type": "object",
    "properties": {
        "dimension": {"type": "string"},
        "parent": {"type": "string"},
        "leaves": {"type": "boolean"},
        "subset": {"type": "string"},
        "where": {"type": "object"},
    },
    "required": ["dimension"],
}
SANDBOX = {"type": "string"}  # read from a sandbox instead of the committed base
SB = {"sandbox": {"type": "string"}}
STR = {"type": "string"}


def _rule_functions() -> str:
    """The functions and operators a format 1 rule can use, from the registry (4b.1)."""
    from .functions import REGISTRY, callable_names
    ops = ["+", "-", "*"] + [f.operator for f in REGISTRY.values() if f.operator]
    return (f"Functions: {', '.join(callable_names(1))}; operators: {' '.join(ops)}. "
            "A branch of if may be stet (the cell takes typed input there); input([X]) reads the typed value under a rule cell. "
            'attr(Dim, "Attribute") reads the cell\'s attribute (a date attribute as a day number); date("2025-11-13") is a day number. '
            'A reference can look up an element per cell: FX![Rate, Currency:attr(Entity, "Currency")], Dim:parent(Dim), '
            "or Period:prev(Period) (prev/next, n steps optional), so [Opening] = [Closing, Period:prev(Period)] rolls a balance forward. "
            "A target can list elements: [Budget, Product:{P1, P2}, Value].")


_RULE_FUNCTIONS = _rule_functions()


def _tool(name: str, description: str, properties: dict, required=()) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required)}}


MODEL_TOOLS = ("create_model", "rename_model", "copy_to_model", "delete_model", "restore_model", "export_model", "import_model", "server_log")  # the server's own, not a model's

GUIDE_DIR = Path(__file__).resolve().parent.parent / "engine" / "src" / "guide"  # the Rust server's own files
GUIDE_TOPICS = json.loads((GUIDE_DIR / "topics.json").read_text())

TOOLS = [
    _tool("guide", "How to use niisa well, by topic: " + "; ".join(f"{t['name']}: {t['about']}" for t in GUIDE_TOPICS)
          + " Call it without topic first; any connected session may.",
          {"topic": {"type": "string", "enum": [t["name"] for t in GUIDE_TOPICS]}}),
    _tool("describe_model", "Cubes, dimensions with their hierarchies, typed measures, rules, open sandboxes and "
          "conventions. Call this first. Pass sandbox to see a sandbox's structure. cube or dimension describes only that part "
          "(a dimension with its outline up to 500 elements); document: true gives the model document (format 1) it compiles "
          "from in place of the summary. Without model, on a server of several models, it lists them, each with its "
          "description, rules and the links it reads from other models (from_model, from_cube): the map of how they feed each other.",
          {"sandbox": SANDBOX, "document": {"type": "boolean"}, "cube": STR, "dimension": STR}),
    _tool("search_elements", "Find elements by name or alias (partial, case-insensitive), with parents and close matches. "
          "Pass sandbox to search a sandbox's structure.",
          {"query": STR, "dimension": STR, "limit": {"type": "integer", "default": 20}, "sandbox": SANDBOX}, ["query"]),
    _tool("list_functions", "The functions and operators rules can use: how to write each, its arguments, what it does "
          "and an example.", {}, []),
    _tool("read_slice", "A grid: one dimension on rows, optionally one on columns, the rest fixed by filter. An axis is {dimension, "
          "parent or subset (e.g. \"#_Leaves\"), leaves: true for every leaf under parent, where: attribute filter e.g. "
          "{\"Region\": \"APAC\", \"Headcount\": {\">\": 10}}, operators =, !=, in, contains (text, ignoring case), <, <=, >, >=}. Empty rows are left out. top N keeps the largest rows; "
          "compare_with adds a comparison and variance column. formatted: true adds each value's display text (text, texts, "
          "compare_text, variance_text) in the cell's format, for reports; locale (en-US by default, en-AU, en-GB, de-DE, fr-FR, "
          "de-CH) sets the separators and date form. A cell your roles may not read shows as {\"access\": \"none\"}; a row whose "
          "cells they may read but not write has read_only (true, or those columns). More rows than limit: total_rows "
          "and next_offset come back; offset skips that many rows, for the next page.",
          {"cube": STR, "rows": AXIS, "columns": AXIS, "filter": CELL, "compare_with": CELL, "top": {"type": "integer"},
           "include_empty": {"type": "boolean"}, "limit": {"type": "integer", "default": 25}, "offset": {"type": "integer"},
           "sandbox": SANDBOX, "formatted": {"type": "boolean"}, "locale": STR},
          ["cube", "rows"]),
    _tool("read_cells", "Read up to 500 cells, totals or leaves. Pass sandbox to read a sandbox. formatted: true adds each "
          "value's display text in the cell's format (\"text\": \"41.1%\"), for reports; locale (en-US by default, en-AU, en-GB, "
          "de-DE, fr-FR, de-CH) sets the separators and date form. Values stay exact either way. A cell your roles may not read "
          "reads as {\"access\": \"none\"}, distinct from empty (null); one they may read but not write has \"access\": \"read\".",
          {"cube": STR, "cells": {"type": "array", "items": CELL}, "sandbox": SANDBOX, "formatted": {"type": "boolean"}, "locale": STR},
          ["cube", "cells"]),
    _tool("create_sandbox", "Start a private sandbox: from the base, from_sandbox (copies its writes), revert_version N "
          "(undoes commit N alone: what it changed, added or deleted; commit it to roll back), or restore_version N (the whole "
          "model as it was at version N, 0 = as loaded; commit it to go back, as a new version). Any tool's sandbox, from_sandbox "
          "or against takes the sandbox's id or, while no other open sandbox has it, its name. A deleted object comes back under its "
          "name; if something made since holds it, rename_to gives it another, e.g. {\"Orders\": \"Orders 2026\"}.",
          {"name": STR, "from_sandbox": STR, "revert_version": {"type": "integer"}, "rename_to": {"type": "object"},
           "restore_version": {"type": "integer"}}),
    _tool("write_cells", "Write values (decimal strings; \"\" or \"0\" clears; text cells take a string, mode set only). Leaves take the "
          "value. A total needs spread: proportional (follows its inputs, or another slice's with shape_from, e.g. "
          "{\"Time\": \"FY2025\"}), equal, repeat (each leaf takes the value itself) or last_pattern. A spread fills at most "
          "settings.max_new_spread_cells empty cells. mode set, add (on top) or scale (multiply, e.g. \"0.97\"). All cells "
          "are checked before any is written.",
          {"sandbox": STR, "cube": STR,
           "cells": {"type": "array", "items": {"type": "object", "properties": {"cell": CELL, "value": {"type": ["string", "number"]}},
                                                "required": ["cell", "value"]}},
           "op_id": STR, "spread": {"type": "string", "enum": SPREAD_METHODS},
           "mode": {"type": "string", "enum": WRITE_MODES, "default": "set"}, "shape_from": CELL},
          ["cube", "cells"]),
    _tool("diff_sandbox", "Input cells a sandbox changed, base changes since it branched, and conflicts. Pass cells to "
          "compare totals, e.g. EBITDA. Number cells a revert or restore brought back past a removed dimension are counted "
          "(brought_back), not listed; so are the cells a remove with keep sum made (summed).",
          {"sandbox": STR, "against": {"type": "string", "description": "Another sandbox (default: the base)."},
           "cube": STR, "cells": {"type": "array", "items": CELL}, "limit": {"type": "integer", "default": 50}},
          ["sandbox"]),
    _tool("refresh_sandbox", "Rebase a sandbox onto the latest base, keeping its writes; reports cells both changed.", SB, ["sandbox"]),
    _tool("validate_sandbox", "Check a sandbox without committing (commit_sandbox runs the same checks).", SB, ["sandbox"]),
    _tool("commit_sandbox", "Validate and apply a sandbox to the base, then close it. Returns the new version. A sandbox whose "
          "refresh found that its values replace changes other commits made since it branched commits only with keep_mine: true.",
          {"sandbox": {"type": "string"}, "keep_mine": {"type": "boolean", "description": "Replace the other commits' changes "
           "a refresh found (default false: refused, naming them)."}}, ["sandbox"]),
    _tool("discard_sandbox", "Drop a sandbox and its writes.", SB, ["sandbox"]),
    _tool("explain_cell", "Why a cell has its value: its input, its rule and inputs, or the leaves that sum to it, plus "
          "its change history. trace: true also follows the chain of calculated cells back (the first calculated cell each "
          "rule reads) and says where it stops: a division by empty, an empty lookup in another cube, or only inputs. For a caller "
          "limited by grants, inputs and contributors it cannot read are counted (inputs_you_cannot_read, contributors_you_cannot_read), "
          "never named or valued; a cell it may read but not write has access: read and read_only_because (the rights rule, "
          "or the grants).",
          {"cube": STR, "cell": CELL, "sandbox": SANDBOX, "trace": {"type": "boolean", "default": False}}, ["cube", "cell"]),
    _tool("drill_through", "Input leaf cells under a cell, largest first. Cells the caller may not read are counted "
          "(input_cells_you_cannot_read), not listed.",
          {"cube": STR, "cell": CELL, "sandbox": SANDBOX, "limit": {"type": "integer", "default": 20}}, ["cube", "cell"]),
    _tool("save_subset", "Create, replace or delete (delete: true) a named subset of a dimension. definition: optional stages applied in "
          "order: hierarchy {\"below\": \"Group\", \"leaves\": true} (or above, depth, totals, level), text {\"regex\": \"^AU\"} "
          "(names, or \"on\": an attribute), where {\"Region\": \"APAC\"}, data {\"cube\": ..., \"cell\": {...}, \"top\": 10}, "
          "picklist {\"elements\": [\"A\", \"B\"], \"mode\": \"only\"} (or add_front, add_end), sort {\"by\": \"name\"}. A fixed list "
          "of members is {\"picklist\": {\"elements\": [...], \"mode\": \"only\"}}; a total and its leaves is {\"hierarchy\": "
          "{\"below\": \"FY27\", \"leaves\": true}} plus the total in a picklist with add_front. scope shared (default; in a sandbox, model admin) or private (your own: any reader saves or deletes it with no sandbox, committed at once, and only you see it).",
          {"sandbox": STR, "dimension": STR, "name": STR, "definition": {"type": "object"}, "delete": {"type": "boolean"},
           "op_id": STR},
          ["dimension", "name"]),
    _tool("save_grant", "Give a role a right on an element or a subset of a dimension, on an attribute (none hides it: not listed, "
          "not usable in where, its alias values name nothing, its cells read as no access; read limits nothing), or with none of them on the "
          "dimension itself (none hides the dimension and every cube that uses it from the role; read limits nothing; maintain lets a model writer change "
          "its elements with add_elements, move_element, rename, delete_element, set_metadata on one element and load_dimension, as far as its element "
          "grants allow), or take it away (delete: true), in a sandbox. "
          "right: none (hidden), read or write. A grant on a total covers what is under it; a subset must be shared and have no "
          "data stage. Roles are those of the server's access store. A caller whose roles have grants in a dimension cannot name or search for the elements none of its roles may read, and describe_model, reads and exports leave them out (a total keeps its full value). A cell's right is each role's lowest over the dimensions, then the highest across roles: a cell no role may read reads as {\"access\": \"none\"}, and write_cells, spreads, copy_slice and load_data refuse cells it may not write; commit_sandbox checks them again.",
          {"sandbox": STR, "dimension": STR, "role": STR, "element": STR, "subset": STR, "attribute": STR, "right": {"type": "string", "enum": ["none", "read", "write"]},
           "delete": {"type": "boolean"}, "op_id": STR},
          ["dimension", "role"]),
    _tool("save_rights", "Give a role a rights rule on a cube, or on a slice of it, or take it away (delete: true), in a sandbox. "
          "rule: one line of the rule language giving a right by name, \"none\", \"read\" or \"write\", such as "
          "if(Status![Closed] = 1, \"read\", \"write\"); an empty result is write. A rights rule only lowers a role's right. "
          "slice ({dimension: element}) limits it to that element and what is under it; one rule per role, cube and slice. deciders: roles "
          "that may write the cells it reads, besides model admins. A rule varies over at most 1,000,000 combinations of the dimensions it reads; "
          "describe_model lists each rule and the dimensions it varies over.",
          {"sandbox": STR, "role": STR, "cube": STR, "rule": STR, "slice": {"type": "object"}, "deciders": {"type": "array", "items": STR},
           "delete": {"type": "boolean"}, "op_id": STR},
          ["role", "cube"]),
    _tool("check_rights", "Model admins: each role's right on a dimension's elements, worked out from its grants, in the base or a sandbox. "
          "Per role: whether the dimension limits it (a role with no grant in it is not limited), how many elements it may write, read "
          "or not see, and for the elements named, the right, the grant that decides it and the granted total it inherits from. "
          "Grants limit which elements a caller can name, search for, describe and read; see save_grant.",
          {"sandbox": STR, "dimension": STR, "roles": {"type": "array", "items": STR}, "elements": {"type": "array", "items": STR}},
          ["dimension", "roles"]),
    _tool("save_rule", "Add, replace, move or delete a cube's rule: rule is \"rule <name> for leaves|totals|all: <target> = "
          "<expression>\" or {\"rule\": ..., \"description\": ...}; an existing name replaces that rule in place, a new one "
          "goes last or before the rule named by before; name with delete: true deletes. Refused if a rule would "
          "calculate a cell holding an input. " + _RULE_FUNCTIONS,
          {"sandbox": STR, "cube": STR, "rule": {"type": ["string", "object"]}, "before": STR, "name": STR, "delete": {"type": "boolean"},
           "op_id": STR},
          ["cube"]),
    _tool("set_metadata", "Change labels and settings: with no target the model's description and settings; with dimension (and element "
          "or attribute) or cube, its description; a dimension's default element and display_alias; a dimension's closed_through, the last "
          "element whose data is complete (e.g. Month \"Nov-26\": reads that also cover later elements say so); an element's unit; aliases adds names for an "
          "element. \"\" clears. type (an element) and default_type (a cube) change cell types, e.g. fixed(2) to fixed(4): values are "
          "kept; a narrower type is refused where values have more decimals unless round is true. Numbers becoming text keep their "
          "text; text becoming a number must read as one, unless clear is true (the rest are cleared). An element's type sets cell "
          "types only in cubes whose type_dimensions list its dimension: type_dimensions (a cube) sets that list, e.g. [\"Measure\"], "
          "and the cube's cells retype the same way. format (an element) and default_format (a cube) say how numbers are shown, e.g. "
          "\"#,##0\", \"#,##0.00\", \"0.0%\", \"$#,##0\", \"#,##0;(#,##0)\"; stored values stay exact. A cell takes the format of the first "
          "type_dimensions element that has one, then the cube's default_format.",
          {"sandbox": STR, "dimension": STR, "element": STR, "attribute": STR, "cube": STR, "description": STR, "unit": STR, "default": STR, "display_alias": STR,
           "closed_through": STR, "aliases": {"type": "array", "items": {"type": "string"}}, "settings": {"type": "object"}, "type": STR, "format": STR,
           "default_type": STR, "default_format": STR,
           "type_dimensions": {"type": "array", "items": {"type": "string"}},
           "round": {"type": "boolean"}, "clear": {"type": "boolean"},
           "op_id": STR},
          []),
    _tool("add_elements", "Add elements as outline lines (two spaces per level; '-', '~' or '*w ' weight prefixes): under an existing "
          "total (after one of its children), as a new hierarchy (hierarchy names it), or standalone leaves. metadata: a "
          "type, unit, description or aliases per new element, e.g. {\"Headcount\": {\"type\": \"fixed(1)\"}}. under may be a "
          "leaf, which becomes a total: its inputs move to move_to (one of the new children) or are cleared with clear: true; "
          "rules_area_changed lists the rules whose area moves with it (cells covered at each element, before and after).",
          {"sandbox": STR, "dimension": STR, "elements": {"type": "array", "items": {"type": "string"}}, "under": STR,
           "hierarchy": STR, "metadata": {"type": "object"}, "after": STR, "move_to": STR, "clear": {"type": "boolean"},
           "op_id": STR},
          ["dimension", "elements"]),
    _tool("add_dimension", "Add a dimension, in a sandbox: a dimension object as the model format writes it, e.g. "
          "{\"name\": \"Product\", \"description\": \"What we sell\", \"hierarchies\": {\"Products\": [\"All Products\", \"  Widgets\"]}}. "
          "Give it a description, as here (set_metadata changes it later). add_cube puts it in a cube.",
          {"sandbox": STR, "dimension": {"type": "object"}, "op_id": STR},
          ["dimension"]),
    _tool("add_attribute", "Declare an attribute of a dimension, in a sandbox: kind text, alias, numeric (with type, "
          "e.g. \"fixed(0)\") or date (values \"2025-11-13\" or \"13 Nov 2025\"; rules read a day number). Give a description when the name does not say what it means (set_metadata changes it later). Many values: load_dimension with a column per attribute; a few: write_cells to '#_<Dimension>'.",
          {"sandbox": STR, "dimension": STR, "name": STR, "kind": {"type": "string", "enum": ["text", "alias", "numeric", "date"]},
           "type": STR, "description": STR, "op_id": STR},
          ["dimension", "name", "kind"]),
    _tool("add_cube", "Add an empty cube, in a sandbox: a cube object as the model format writes it, e.g. {\"name\": \"Sales\", "
          "\"description\": \"Monthly sales by product\", \"dimensions\": [\"Product\", \"Time\", \"Measure\"], \"rules\": [...]}. "
          "Give it a description, as here (set_metadata changes it later).",
          {"sandbox": STR, "cube": {"type": "object"}, "op_id": STR},
          ["cube"]),
    _tool("restructure_cube", "Change a cube's dimensions, in a sandbox: steps applied in order. add: {\"add\": \"Currency\", "
          "\"at\": \"AUD\", \"position\": 2}: the cube's cells go to leaf at (default: where a read without the dimension looks, "
          "its first leaf at weight 1; a flat dimension's first element, which becomes its default); position places it in the "
          "order people see (default last). Other cubes' rules reading the cube get the dimension pinned so they read what they "
          "read (rules_rewritten). remove: {\"remove\": \"Version\", \"keep\": \"Budget\"}, in a call of its own: the cube "
          "keeps the cells on leaf keep and drops the rest (dimensions_removed counts them; a revert or restore_version past the "
          "commit brings them back); rules naming keep lose that item (rules_rewritten), and any other use of the dimension by "
          "rules or subsets refuses the step, listed. keep: \"sum\" (or keep left out) sums each cell over the dimension into the "
          "total a read without it looks at, by weight, as that total showed it (round: true rounds sums with more decimals than "
          "the cell holds; refused with text cells, with the sandbox's own writes to the cube, or where the dimension has no "
          "total); rules on the cube are worked out again on the sums, so a price times a quantity changes; diff_sandbox counts "
          "the cells made (summed). add and remove are refused while another model's link reads the cube. "
          "order: [{\"order\": [\"Version\", \"Month\", \"Product\"]}], every dimension once: what describe_model, export and "
          "the Explorer show; metadata only. Reverting puts the cube back.",
          {"sandbox": STR, "cube": STR, "steps": {"type": "array", "items": {"type": "object"}}, "op_id": STR},
          ["cube", "steps"]),
    _tool("rename", "Rename an element, dimension, cube or attribute, in a sandbox. Everything that names it follows: outlines, "
          "metadata, subsets, links and rule texts (rewritten where they name it, as written otherwise); its data stays. "
          "Elements and attributes need their dimension. diff_sandbox lists the rewritten rules; reverting renames back.",
          {"sandbox": STR, "kind": {"type": "string", "enum": ["element", "dimension", "cube", "attribute"]}, "from": STR, "to": STR,
           "dimension": STR, "op_id": STR},
          ["kind", "from", "to"]),
    _tool("move_element", "Move an element, with what is under it, in a sandbox: from one parent to another (from and to), "
          "reweight it where it is (from = to, with weight), put it under a further parent too (to only), or take it out of a "
          "parent (from only). before puts it before a child of to (else last). Its id and cells stay; totals_changed lists "
          "the totals whose make-up changes. Reverting moves it back. A to that is a leaf holding inputs becomes a total: "
          "they move to the element (move_to, the element's name; it must be a leaf) or are cleared with clear: true; where the "
          "element holds a value already the move is refused, the cells listed. The last child's move out of a total makes it a "
          "leaf: keep_value: true keeps the total's values as its inputs (values_kept counts them; cells a rule calculates are "
          "left to it). When a leaf becomes a total or the reverse, rules_area_changed lists the rules whose area moves with it "
          "(a rule for leaves now covers the new leaves, not the new total): check those rules.",
          {"sandbox": STR, "dimension": STR, "element": STR, "from": STR, "to": STR,
           "weight": {"anyOf": [{"type": "number"}, {"type": "string"}]}, "before": STR, "op_id": STR,
           "move_to": STR, "clear": {"type": "boolean"}, "keep_value": {"type": "boolean"}},
          ["dimension", "element"]),
    _tool("delete_element", "Delete an element, in a sandbox. Refused while a rule, subset, link or the dimension's default "
          "names it (the error lists them), or when it is the dimension's last element. Its cells and attribute values are "
          "cleared (cells_cleared counts them) and its children stay; a hierarchy it tops goes, a total whose last child it was "
          "becomes a leaf; totals_changed lists the totals above it. Its name is free for a new element. Reverting the commit brings it all back.",
          {"sandbox": STR, "dimension": STR, "element": STR, "op_id": STR},
          ["dimension", "element"]),
    _tool("delete_cube", "Delete a cube, in a sandbox. Refused while another cube's rules or another model's link read it. "
          "It keeps its rules and cells, hidden (cells_kept counts its inputs), and its name is free for a new cube; reverting "
          "the commit brings it back as it was.",
          {"sandbox": STR, "cube": STR, "op_id": STR},
          ["cube"]),
    _tool("delete_dimension", "Delete a dimension, in a sandbox. Refused while a cube uses it, or a rule, link or another model's "
          "link names it. Its attribute values are kept, hidden (cells_kept counts them), and its name is free for a new dimension; "
          "reverting the commit brings it back as it was.",
          {"sandbox": STR, "dimension": STR, "op_id": STR},
          ["dimension"]),
    _tool("delete_attribute", "Delete an attribute of a dimension, in a sandbox. Refused while a rule, subset, the display_alias or "
          "another model's link uses it. Its values are cleared (cells_cleared counts them), and its name is free for a new attribute; "
          "reverting the commit brings it back with them.",
          {"sandbox": STR, "dimension": STR, "attribute": STR, "op_id": STR},
          ["dimension", "attribute"]),
    _tool("save_link", "Add a link, or replace the one of that name, in a sandbox: a read-only cube in this model holding a slice "
          "of another model's cube. link: {\"name\", \"model\" (the source model), \"cube\" (its cube), \"pins\": {source dimension: "
          "element}, \"map\": {this model's dimension: source dimension, or {\"dimension\", \"attribute\"} whose value names the "
          "element here}, \"type\"?, \"description\"?}. Source dimensions neither pinned nor mapped are summed. The server checks "
          "the source; the link is filled once committed (in the sandbox it reads empty). Rules read it as Name![...].",
          {"sandbox": STR, "link": {"type": "object"}, "op_id": STR},
          ["link"]),
    _tool("delete_link", "Delete a link, in a sandbox. Refused while rules read it. Its cube is hidden and filled no more; "
          "reverting the commit brings it back.",
          {"sandbox": STR, "link": STR, "op_id": STR},
          ["link"]),
    _tool("load_dimension", "Load a dimension's elements, parents, weights, types and attribute values from a table: file (CSV or "
          "Parquet in the import folder) or rows (objects). Columns: element (required; or child, :child), parent (blank: none; or "
          ":parent), weight (default 1; or :weight), type (or nodetype, :nodetype: a cell type such as fixed(2) or text; total and numeric, as the export writes, and C and "
          "N are ignored, S means text); every other column is an attribute (declared as text if new) unless ignore_columns leaves it out (true: all of them; "
          "or a list of column names); "
          "an element may have a row per parent. Adds new "
          "elements and sets attribute values (an empty field leaves a value as it is); move: true also gives existing elements "
          "the table's parents and weights; delete: true deletes elements the table does not list. A new dimension name creates "
          "it (give it a description with set_metadata after). With sandbox, the steps go there; else in a sandbox of its own that is committed (dry_run: reported, not kept). "
          "not_applied lists what the table changes but the load left alone.",
          {"dimension": STR, "file": {"anyOf": [STR, {"type": "array", "items": STR}]}, "rows": {"type": "array", "items": {"type": "object"}},
           "sandbox": STR, "move": {"type": "boolean"}, "delete": {"type": "boolean"}, "dry_run": {"type": "boolean"},
           "ignore_columns": {"anyOf": [{"type": "boolean"}, {"type": "array", "items": STR}]}, "op_id": STR},
          ["dimension"]),
    _tool("apply_model_document", "Make a sandbox's structure a whole model document: take describe_model's document, change it, pass it back. "
          "The difference becomes structure changes, all or nothing, listed in changes. Only additions and label changes; "
          "anything else is refused, naming the parts.",
          {"sandbox": STR, "document": {"type": "object"}, "op_id": STR},
          ["document"]),
    _tool("undo_structure", "Take back a sandbox's latest structure changes (steps, default 1). Writes to elements or cubes "
          "they added are dropped.",
          {"sandbox": STR, "steps": {"type": "integer", "default": 1}, "op_id": STR},
          ["sandbox"]),
    _tool("export", "Export from the committed model as CSV: what is cube (its input cells; rule_values: true adds the cells "
          "rules calculate), dimension (element, parent, weight, type: the shape load_dimension reads), attributes (a "
          "dimension's attribute values) or rules (a cube's rules as text); name is the cube or dimension. Up to 10000 rows "
          "come back as content (CSV text); file writes it to the import folder instead (load_data and load_dimension read it by that name).",
          {"what": STR, "name": STR, "rule_values": {"type": "boolean"}, "file": STR},
          ["what", "name"]),
    _tool("load_cube", "Add a new cube and load its data from files in the import folder: every column but the value column "
          "('value' or '#value') names an existing dimension, in the cube's order (load_dimension first for any that is missing), "
          "as a cube export writes it. The rows are checked against the new cube as load_data checks them; dry_run reports and "
          "changes nothing. Otherwise the cube is committed, then its data (two versions); refused rows stop it before anything "
          "is committed, unless skip_refused. description and default_type go to the new cube.",
          {"cube": STR, "file": {"anyOf": [STR, {"type": "array", "items": STR}],
                                 "description": "A file or folder name in the import folder, or a list of them (all with the same columns)."},
           "description": STR, "default_type": STR, "round": {"type": "boolean"}, "dry_run": {"type": "boolean"},
           "skip_refused": {"type": "boolean"}, "op_id": STR,
           "decimal": {"type": "string", "enum": [".", ","], "description": "With ',' points group thousands (1.234,56); default: the model's setting."}},
          []),
    _tool("load_data", "Load input cells from CSV or Parquet files in the model's import folder and commit them. A file has a column "
          "per dimension and a value column; rows are checked as write_cells checks cells. mode set (default) or add; "
          "clear empties a slice first ({} for the whole cube). A refused row stops the load unless skip_refused; extra "
          "decimals are refused unless round. dry_run reports without loading; loads: several cubes in one commit.",
          {"cube": STR, "file": {"anyOf": [STR, {"type": "array", "items": STR}],
                                 "description": "A file or folder name in the import folder, or a list of them."},
           "mode": {"type": "string", "enum": ["set", "add"], "default": "set"}, "clear": CELL,
           "round": {"type": "boolean"},
           "dry_run": {"type": "boolean"}, "skip_refused": {"type": "boolean"},
           "op_id": STR,
           "decimal": {"type": "string", "enum": [".", ","], "description": "With ',' points group thousands (1.234,56); default: the model's setting."},
           "loads": {"type": "array",
                     "items": {"type": "object", "properties": {"cube": STR, "file": {"anyOf": [STR, {"type": "array", "items": STR}]},
                                                                 "mode": {"type": "string", "enum": ["set", "add"]}, "clear": CELL},
                               "required": ["cube", "file"]}}},
          []),
    _tool("copy_slice", "Copy a slice's number inputs onto another of the same cube: source and target name the same dimensions, e.g. "
          "{\"Year\": \"2025\"} to {\"Year\": \"2026\"} (a total onto a total of the same outline). filter limits the other "
          "dimensions; factor multiplies (\"1.05\"), rounded to the cell's decimals; mode set (default) makes the target "
          "the copy, add adds on top. Text and float cells are left as they are.",
          {"sandbox": STR, "cube": STR, "source": CELL, "target": CELL, "filter": CELL, "factor": {"type": ["string", "number"]},
           "mode": {"type": "string", "enum": ["set", "add"], "default": "set"},
           "op_id": STR},
          ["cube", "source", "target"]),
    _tool("create_model", "Create an empty model (a database) in the server's models folder: name (letters, digits, spaces, '.', '-' "
          "or '_'), optionally a description. Then build it in a sandbox: add_dimension, add_cube, commit_sandbox.",
          {"name": STR, "description": STR}, ["name"]),
    _tool("rename_model", "Rename a model; refused while it has open sandboxes.", {"model": STR, "name": STR}, ["model", "name"]),
    _tool("delete_model", "Move a model, with its data and history, to the trash (a .trash folder in the models folder). Refused while "
          "other models' links read it, while it has open sandboxes, or when it is the server's last model. restore_model brings it back.",
          {"model": STR}, ["model"]),
    _tool("restore_model", "Bring a model delete_model moved to the trash back, as it was.", {"model": STR}, ["model"]),
    _tool("copy_to_model", "Copy a dimension, or a cube with the dimensions to_model lacks, from model into to_model, with their input "
          "cells (data: false for the structure alone). It goes into a new sandbox of to_model, returned as sandbox: commit it there.",
          {"model": STR, "to_model": STR, "dimension": STR, "cube": STR, "data": {"type": "boolean", "default": True}}, ["model", "to_model"]),
    _tool("export_model", "Write a model as one package file (<name>.niisa.tar.gz) in the models folder's packages folder: its "
          "structure and committed input cells, without its history or open sandboxes, to give the model to someone else (they "
          "import it with import_model). file names it (default '<model> v<version>.niisa.tar.gz').",
          {"model": STR, "file": STR}),
    _tool("import_model", "Make a new model from a package file (export_model) in the models folder's packages folder; name gives "
          "it another name (default the package's). Its history starts at the import.",
          {"file": STR, "name": STR}, ["file"]),
    _tool("server_log", "The server's log, newest first: starts, models that could not be opened, commits, refused and slow calls, "
          "errors. Filters: level (that or worse), kind, model, tool, since and until (ISO times), text (words that must all appear "
          "in the event, any case); startup: true gives this run's start step by step. limit: default 50, at most 500. Call "
          "arguments are left out.",
          {"level": {"type": "string", "enum": ["debug", "info", "warn", "error"]}, "kind": STR, "model": STR, "tool": STR, "since": STR,
           "until": STR, "text": STR, "startup": {"type": "boolean"}, "limit": {"type": "integer"}}, []),
    # 0.2 item 10 (the user, Dec 29): a ready-to-file issue; it sends nothing.
    _tool("report_issue", "When niisa does something wrong or confusing, write a ready-to-file issue: what happened (summary), "
          "the version, the model's shape (dimensions with sizes and levels, cubes, rules), the call and niisa's answer (call "
          "{tool, arguments, answer}, or by default this session's last refused call), and for server admins the server's "
          "latest warnings. Element names appear only where the call named them; include_elements adds every element and "
          "include_values the cells the call touched: only when the person agrees. It sends nothing: it returns title and "
          "body and saves them in the models folder's reports/; show them to the person, who files the issue.",
          {"summary": STR, "title": STR, "call": {"type": "object"}, "last_error": {"type": "boolean"},
           "include_elements": {"type": "boolean"}, "include_values": {"type": "boolean"}}, ["summary"]),
    # Milestone 10 step 3: the access store's tools, offered only to a server admin of a server
    # that has one (docs/identity-and-access.md).
    _tool("list_access", "Server admins: who may do what on this server: principals with their roles, grants (role, model, "
          "cube, right) and tokens (id, principal, models, ceiling, expiry, last use; never the token itself).", {}, []),
    _tool("create_principal", "Server admins: add a principal (an agent or person a session acts for) or change it: roles replaces "
          "its roles (server-admin: everything; nobody: nothing; others hold what grant gives them), kind is agent or person. "
          "remove: true takes it out, with its tokens. On a server with access control off (no access store), turn_on: true "
          "turns it on first: you become server admin, then a principal the store does not hold may do nothing, on every model; "
          "ask the person running the server before you do.",
          {"name": STR, "roles": {"type": "array", "items": STR}, "kind": {"type": "string", "enum": ["agent", "person"]},
           "remove": {"type": "boolean"}, "turn_on": {"type": "boolean"}}, ["name"]),
    _tool("create_token", "Server admins: a token for a principal, shown once (niisa keeps only its hash): what a session giving "
          "it may do is the principal's rights, cut to models (default: every model it can reach) and to ceiling (read or write; "
          "default: none). expires: days (\"30d\") or \"never\"; default 90 days. Agents give it with niisa connect --token.",
          {"principal": STR, "models": {"type": "array", "items": STR}, "ceiling": {"type": "string", "enum": ["read", "write"]},
           "expires": STR}, ["principal"]),
    _tool("revoke_token", "Server admins: revoke a token by its id (list_access shows them); a session using it is refused from "
          "its next call.", {"id": STR}, ["id"]),
    _tool("grant", "Server admins: give a role a right on a model (none, read, write or admin) or on one of its cubes (none, read "
          "or write, overriding the model's right for that cube). It replaces the role's grant there; it takes effect on the next call.",
          {"role": STR, "model": STR, "cube": STR, "right": {"type": "string", "enum": ["none", "read", "write", "admin"]}},
          ["role", "model", "right"]),
    _tool("revoke", "Server admins: take a role's grant on a model, or on one of its cubes, away.",
          {"role": STR, "model": STR, "cube": STR}, ["role", "model"]),
    _tool("activity", "Who changed what in a model, newest first: each commit's version, time, who made it (the principal it acted for, the "
          "connection and the name its program gave), the call (commit_sandbox, write_cells, load_data, load_dimension...), the sandbox, what a revert "
          "undid, cells changed per cube and structure changes. cube or dimension: only the commits that changed it (a dimension's "
          "elements, structure and attribute values). Filters: by, tool, sandbox, since and until (ISO times), text (words that must "
          "all appear in the commit's record, any case). offset and limit (default 50, at most 200) page. With version and cube: "
          "that commit's cells in the cube, old and new, paged. Commits made before niisa kept this say 'not recorded'.",
          {"model": STR, "cube": STR, "dimension": STR, "by": STR, "tool": STR, "sandbox": STR, "since": STR, "until": STR, "text": STR,
           "version": {"type": "integer"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, []),
    _tool("batch", "Several tool calls in one, in order, as if made one by one: calls, up to 25 of {\"tool\": name, \"arguments\": "
          "{...}}. A later call can name a sandbox an earlier one created by its name. Stops at the first refused call; "
          "the calls before it stay done.",
          {"calls": {"type": "array", "items": {"type": "object", "properties": {"tool": STR, "arguments": {"type": "object"}},
                                                "required": ["tool"]}}},
          ["calls"]),
]


ADMIN_TOOLS = ("list_access", "create_principal", "create_token", "revoke_token", "grant", "revoke")  # step 3
# Offered when access control is off, to see that and to turn it on (the user, Dec 29).
OFF_TOOLS = ("list_access", "create_principal")
OFF_NOTE = "Access control is off on this server: it has no access store, so every session has every right, on every model."
OFF_INSTRUCTIONS = ("Access control is off on this server (no access store): every session has every right. Turn it on only when "
                    "the person running the server asks (guide topic rights says how). ")


def off_suggestion(by: str) -> str:
    return (f"To turn it on, call create_principal with turn_on: true: you ({by}) become server admin first, then a principal the "
            "store does not hold may do nothing, on every model of this server. Ask the person running the server first; they "
            "can also run niisa access on, or press Turn on in the Explorer's Access tab.")

for _t in TOOLS:  # 8a.6b: every tool works on a model, by default the only one
    if _t["name"] not in MODEL_TOOLS and _t["name"] not in ADMIN_TOOLS and _t["name"] != "guide":
        _t["inputSchema"]["properties"]["model"] = STR


# Milestone 10 step 2 (docs/identity-and-access.md): the right each tool needs on its model. read:
# read; write: sandboxes, writes and commits of data; admin: structure, rules, links, subsets and
# model export; server: a server admin's (models, the server log). A cube named in the call is
# checked at the cube's right; batch checks each call in it.
# security step 5b: the tools a right of maintain on a dimension lets a writer use on it, without model admin
MAINTAIN_TOOLS = ("add_elements", "load_dimension", "move_element", "rename", "delete_element", "set_metadata")
# and the structure operations a sandbox of theirs may hold for its commit
LINK_HIDDEN = "Filled by a link from a cube you cannot read; its definition is not shown."  # security step 5c
MAINTAIN_OPS = ("add_elements", "move_element", "delete_element", "restore_element")


def private_save(tool: str, args: object) -> bool:
    """hub.rs private_save: a save_subset without a sandbox, which saves or deletes the caller's own
    private subset (security step 5d)."""
    return (tool == "save_subset" and isinstance(args, dict) and not args.get("sandbox")
            and (bool(args.get("delete")) or (isinstance(args.get("definition"), dict) and args["definition"].get("scope") == "private")))


def maintain_dimension(tool: str, args: object) -> Optional[str]:
    """hub.rs maintain_dimension: the dimension a call changes through a right of maintain, or
    None when the call is not one maintain covers (rename of an element; set_metadata on one element)."""
    if tool not in MAINTAIN_TOOLS or not isinstance(args, dict):
        return None
    if tool == "rename" and args.get("kind") != "element":
        return None
    if tool == "set_metadata" and (not isinstance(args.get("element"), str) or not args.get("element") or args.get("cube") or args.get("attribute")):
        return None
    d = args.get("dimension")
    return d if isinstance(d, str) and d else None


ACCESS = {
    "guide": "anyone",
    **dict.fromkeys(["describe_model", "search_elements", "list_functions", "read_slice", "read_cells", "explain_cell",
                     "drill_through", "export", "activity", "batch", "report_issue"], "read"),
    **dict.fromkeys(["create_sandbox", "write_cells", "diff_sandbox", "refresh_sandbox", "validate_sandbox", "commit_sandbox",
                     "discard_sandbox", "load_data", "copy_slice"], "write"),
    **dict.fromkeys(["save_subset", "save_grant", "save_rights", "check_rights", "save_rule", "set_metadata", "add_elements", "add_dimension", "add_attribute", "add_cube",
                     "restructure_cube", "rename", "move_element", "delete_element", "delete_cube", "delete_dimension",
                     "delete_attribute", "save_link", "delete_link", "load_dimension", "apply_model_document", "undo_structure",
                     "load_cube", "export_model", "copy_to_model"], "admin"),
    **dict.fromkeys(["create_model", "rename_model", "delete_model", "restore_model", "import_model", "server_log", *ADMIN_TOOLS],
                    "server"),
}
assert sorted(ACCESS) == sorted(t["name"] for t in TOOLS), "every tool needs an access class"


def _cubes_read(spec: object) -> list:
    """The cube names a subset definition reads (any "cube" key, at any depth)."""
    if isinstance(spec, dict):
        found = [spec["cube"]] if isinstance(spec.get("cube"), str) else []
        return found + [c for v in spec.values() for c in _cubes_read(v)]
    if isinstance(spec, list):
        return [c for v in spec for c in _cubes_read(v)]
    return []


def internal_error(problem: str) -> dict:
    """The answer to a call that failed inside niisa (a bug)."""
    return {"error": "InternalError", "problem": f"niisa failed inside this call: {problem}", "valid_options": [],
            "suggestion": "This is a bug in niisa, not in the request, and it is logged. Open sandboxes are kept: "
                          "check what the call did with diff_sandbox, then try the change another way."}


def _dumps(obj) -> str:
    return json.dumps(obj, default=lambda o: str(o) if isinstance(o, Decimal) else repr(o))


BATCH_CALLS = 25  # calls in one batch


COPY_CELLS = 200_000  # copy_to_model copies at most this many cells
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")  # a model's name, also its folder's


def argument_problem(name: str, exc: TypeError) -> str:
    """Python's message, without the class it names before the method from 3.10 on."""
    return re.sub(rf"^[\w.<>]+\.(?={re.escape(name)}\()", "", str(exc))


class Server:
    def __init__(self, api: Optional[Api] = None, log: IO = sys.stderr, call_log: Optional[str] = None,
                 models: Optional[Dict[str, Api]] = None, folder: bool = False, access_folder: Optional[str] = None,
                 principal: Optional[str] = None) -> None:
        """One model (api), or several by name (models; 8a.6b). folder: the server holds a models
        folder, so create_model can add models. call_log: a JSON-lines file that gets one record per
        tool call (time, tool, server ms, request and response size), for usage reports."""
        self.models: Dict[str, Api] = dict(models) if models is not None else {api.model.name: api}
        self._filled: Dict[Tuple[str, str], tuple] = {}  # (reading model, link) -> the versions it was filled at
        self.fill_links()
        self.folder = folder
        self.trash: Dict[str, Api] = {}  # 8b: deleted models, by name, until restored
        self.packages: Dict[str, dict] = {}  # model packages (export_model) by file name: the reference keeps them in memory
        self.log = log
        self.call_log = call_log
        # Milestone 10 (docs/identity-and-access.md): who this session acts for (step 1), and the
        # models folder whose access store says what it may do (step 2; None: nothing is checked).
        import getpass
        self.principal = principal or getpass.getuser()
        self.access_folder = access_folder
        self.viewer_roles: Optional[List[str]] = None  # security step 1c: the caller's, during a call
        self.viewer_hidden: Optional[List[List[str]]] = None  # and per role, the cubes it cannot read
        self.viewer_principal: Optional[str] = None  # step 5d: and its name, for its private subsets
        self.viewer_admin = False  # security step 4b: whether the caller is model admin, during a call
        self.owners: Dict[Tuple[str, str], str] = {}  # (model, sandbox id) -> the principal that opened it
        self.token: Optional[str] = None  # step 3: the token given at initialize (its id)
        self.token_problem: Optional[str] = None
        self.used: Dict[str, int] = {}  # token id -> when last used
        self.handlers: Dict[str, Callable[[dict], Optional[dict]]] = {
            "initialize": self._initialize,
            "ping": lambda _: {},
            "tools/list": self._tools_list,
            "tools/call": self._call,
        }

    @property
    def api(self) -> Api:
        """The model's Api, for a server holding one (the first, when it holds several)."""
        return next(iter(self.models.values()))

    def _initialize(self, params: dict) -> dict:
        named = ((params.get("_meta") or {}) if isinstance(params, dict) else {}).get("niisa/principal")
        if isinstance(named, str) and re.fullmatch(r"[A-Za-z0-9._@-]{1,64}", named):
            self.principal = named  # niisa connect --principal (step 1)
        secret = ((params.get("_meta") or {}) if isinstance(params, dict) else {}).get(acc.TOKEN_META)
        if isinstance(secret, str):
            self._token_at_initialize(secret)
        asked = params.get("protocolVersion")
        return {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO,
                "instructions": (OFF_INSTRUCTIONS if self._access_off() else "") + INSTRUCTIONS}

    def _access_off(self) -> bool:
        return bool(self.access_folder) and self.token is None and acc.is_off(self.access_folder)

    def _call(self, params: dict) -> dict:
        start = time.time()
        result = self._run(params)
        if self.call_log:
            record = {"ts": start, "tool": params.get("name"), "server_ms": round((time.time() - start) * 1e3, 2),
                      "request_chars": len(_dumps(params.get("arguments") or {})),
                      "response_chars": len(result["content"][0]["text"]), "error": result["isError"], "pid": os.getpid()}
            try:
                with open(self.call_log, "a") as handle:
                    handle.write(json.dumps(record) + "\n")
            except OSError as exc:  # a missing drive must not break the tool call
                print(f"call log not written: {exc}", file=self.log)
        return result

    def _run(self, params: dict) -> dict:
        name = params.get("name")
        if name not in {t["name"] for t in TOOLS}:
            raise _RpcError(-32602, f"Unknown tool '{name}'.")
        args = params.get("arguments") or {}
        result, is_error = self._route(name, args)
        return {"content": [{"type": "text", "text": _dumps(result)}], "isError": is_error}

    # ----- models (8a.6b) --------------------------------------------------------------------
    def _route(self, name: str, args: dict) -> tuple:
        """A call to the model it names (model), or to the only one."""
        rights = self._rights()
        if isinstance(rights, dict):
            return rights, True
        for api in self.models.values():
            api.author = self.principal  # explain_cell's history names it
        if name == "guide":  # any connected session: it holds no model's data
            topic = (args or {}).get("topic")
            topic = "start" if topic is None else topic
            names = [t["name"] for t in GUIDE_TOPICS]
            if topic not in names:
                return {"error": "ArgumentError", "problem": f"There is no guide topic {topic!r}.", "valid_options": names,
                        "suggestion": "Call guide without topic to start, or with one of these topics."}, True
            return {"topic": topic, "markdown": (GUIDE_DIR / f"{topic}.md").read_text(), "topics": GUIDE_TOPICS}, False
        refusal = self._server_tool_refusal(rights, name, args)
        if refusal:
            return refusal, True
        if name in ADMIN_TOOLS:
            return self._admin_tool(rights, name, args if isinstance(args, dict) else {})
        if name == "server_log":
            return {"events": [], "note": "The reference server keeps no log."}, False
        if name == "activity":
            return {"commits": [], "note": "The reference server keeps no activity record."}, False
        if name == "report_issue":
            return {"note": "The reference server makes no reports."}, False
        if name in MODEL_TOOLS:
            answer = self._model_call(name, args)
            if name == "copy_to_model" and not answer[1] and isinstance(answer[0], dict) and isinstance(answer[0].get("sandbox"), str):
                to = self._pick(args.get("to_model"))[0] if isinstance(args, dict) else None
                if to:
                    self.owners[(to, answer[0]["sandbox"])] = self.principal
            return answer
        args = dict(args) if isinstance(args, dict) else args
        given = args.pop("model", None) if isinstance(args, dict) else None
        if name == "list_functions" and given in (None, "") and self.models:
            given = next(iter(self.models))  # the same for every model
        if given in (None, "") and len(self.models) > 1 and name == "describe_model" and not args.get("sandbox"):
            listing = self._listing(rights)
            if not rights.all:
                listing["models"] = [m for m in listing["models"] if rights.sees_model(m["name"])]
            return listing, False
        key, refusal = self._pick_for(rights, given)
        if refusal:
            return refusal, True
        refusal = self._access_refusal(rights, key, name, args)
        if refusal:
            return refusal, True
        # security step 1c: the caller's roles, for each call to work out what it may see
        self.viewer_roles, self.viewer_hidden, self.viewer_principal = None, None, None
        if not (rights.all or rights.server_admin):  # hub.rs give_roles: the roles with a right in this model
            counted = rights.roles_in(key, _cube_names(self.models[key].model))
            self.viewer_roles = [r for r, _ in counted]
            self.viewer_hidden = [h for _, h in counted]
            self.viewer_principal = rights.principal  # step 5d: whose private subsets it sees
        self.viewer_admin = self.viewer_roles is not None and rights.model(key) == acc.ADMIN  # step 4b: writes deciding cells
        try:
            if name == "batch":
                return self._batch(args, key)
            answer = self._one(name, args, self.models[key])
        finally:
            self.viewer_roles, self.viewer_principal = None, None
        return self._filter_answer(rights, key, name, answer)

    # ----- rights (milestone 10 step 2; hub.rs) ---------------------------------------------------
    def _token_at_initialize(self, secret: str) -> None:
        if not self.access_folder:
            self.token_problem = "this server serves no models folder, so it holds no tokens"
            return
        try:
            with open(acc.store_path(self.access_folder)) as f:
                store = acc.Store.parse(f.read())
        except OSError:
            self.token_problem = "this server has no access store, so it holds no tokens"
            return
        h = acc.token_hash(secret.strip())
        t = next((t for t in store.tokens if t.hash == h), None)
        if t is None:
            self.token_problem = "it is not a token of this server (or it was revoked)"
            return
        self.token, self.principal = t.id, t.principal

    def _tools_list(self, _: dict) -> dict:
        """The access tools only for a server admin of a server with an access store."""
        rights = self._rights()
        show = bool(self.access_folder) and os.path.exists(acc.store_path(self.access_folder)) and not isinstance(rights, dict) and rights.all
        off = self._access_off()
        return {"tools": [t for t in TOOLS if show or t["name"] not in ADMIN_TOOLS or (off and t["name"] in OFF_TOOLS)]}

    def _rights(self):
        """What this session may do, or the refusal when the store or its token cannot be used."""
        if self.token_problem:
            return acc.token_refused(self.token_problem)
        if not self.access_folder or not os.path.exists(acc.store_path(self.access_folder)):
            if self.token is not None:
                return acc.token_refused("this server has no access store now")
            return acc.everything(self.principal)
        try:
            with open(acc.store_path(self.access_folder)) as f:
                store = acc.Store.parse(f.read())
            if self.token is None:
                return store.rights(self.principal)
            t = store.token(self.token)
            if t is None:
                return acc.token_refused("it was revoked")
            if t.expires is not None and t.expires <= time.time():
                return acc.token_refused(f"it expired at {acc.iso_secs(t.expires)}")
            self.used[t.id] = int(time.time())
            return store.token_rights(t)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return {"error": "AccessStoreBroken", "problem": f"The access store {acc.store_path(self.access_folder)} cannot be used: {exc}.",
                    "valid_options": [], "suggestion": "Tell the person running the server: fix the access store (niisa access shows it, "
                    "niisa grant and niisa principal change it). Every call is refused until it can be read."}

    def _admin_tool(self, rights, name: str, args: dict) -> tuple:
        """The access store's tools (step 3; hub.rs admin_tool)."""
        schema = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
        props, required = list(schema["properties"]), schema["required"]
        bad = next((k for k in args if k not in props), None)
        missing = [r for r in required if r not in args]
        if bad is not None or missing:  # server.rs check_args
            problem = (f"{name}() got an unexpected keyword argument '{bad}'" if bad is not None else
                       f"{name}() missing {len(missing)} required positional argument{'' if len(missing) == 1 else 's'}: "
                       + " and ".join(f"'{m}'" for m in missing))
            return {"error": "ArgumentError", "problem": problem, "valid_options": props,
                    "suggestion": f"Call {name} with only these arguments; required: {', '.join(required) or 'none'}."}, True
        def refused(problem: str) -> tuple:
            return {"error": "ApiError", "problem": problem, "valid_options": [],
                    "suggestion": "list_access shows the principals, roles, grants and tokens."}, True
        if not self.access_folder:
            return {"error": "ApiError", "problem": "This server serves one model, so it has no access store.", "valid_options": [],
                    "suggestion": "Start niisa with --models FOLDER to say who may do what."}, True
        folder = self.access_folder
        text = lambda k: args.get(k) if isinstance(args.get(k), str) and args.get(k) else None  # noqa: E731
        listed = lambda k: [x for x in args[k] if isinstance(x, str)] if isinstance(args.get(k), list) else None  # noqa: E731
        if name == "list_access":
            try:
                store = acc.load_for_change(folder)
            except (OSError, ValueError, KeyError) as exc:
                return refused(str(exc))
            v = {"access": store.shown(self.used)}
            if not os.path.exists(acc.store_path(folder)):
                v["note"] = OFF_NOTE
                v["turn_on"] = off_suggestion(rights.principal)
            return v, False
        if not os.path.exists(acc.store_path(folder)) and not (name == "create_principal" and args.get("turn_on") is True):
            return {"error": "AccessControlOff", "problem": OFF_NOTE, "valid_options": [], "suggestion": off_suggestion(rights.principal)}, True
        by = rights.principal
        try:
            if name == "create_token":
                days = acc.parse_expiry(text("expires"))
                made = {}

                def op(st):
                    made["secret"], what = st.create_token(text("principal") or "", listed("models"), text("ceiling"), days, by)
                    return what
                what = acc.change(folder, by, op)
                return {"token": made["secret"], "id": what["id"], "principal": what["principal"], "models": what["models"],
                        "ceiling": what["ceiling"], "expires": what["expires"],
                        "note": "Shown once: niisa keeps only its hash. The agent gives it with niisa connect --token (or, over HTTP, "
                                "Authorization: Bearer)."}, False
            ops = {"create_principal": lambda st: st.remove_principal(text("name") or "") if args.get("remove")
                   else st.set_principal(text("name") or "", listed("roles"), text("kind")),
                   "grant": lambda st: st.set_grant(text("role") or "", text("model") or "", text("cube"), text("right") or ""),
                   "revoke": lambda st: st.remove_grant(text("role") or "", text("model") or "", text("cube")),
                   "revoke_token": lambda st: st.revoke_token(text("id") or "")}
            return {"done": acc.change(folder, by, ops[name])}, False
        except ValueError as exc:
            return refused(str(exc))

    def _no_model(self, rights, given: object) -> dict:
        problem = f"There is no model '{given}'." if isinstance(given, str) and given else "There is no model this principal may use on this server."
        return {"error": "ApiError", "problem": problem, "valid_options": [n for n in self.models if rights.sees_model(n)],
                "suggestion": "describe_model without model lists the models; create_model makes one."}

    def _pick_for(self, rights, given: object) -> tuple:
        if rights.all:
            return self._pick(given)
        key, refusal = self._pick(given)
        if refusal is None:
            return (key, None) if rights.sees_model(key) else (None, self._no_model(rights, given))
        if isinstance(given, str) and given and not rights.sees_model(given):
            return None, self._no_model(rights, given)
        refusal["valid_options"] = [n for n in refusal.get("valid_options", []) if isinstance(n, str) and rights.sees_model(n)]
        return None, refusal

    def _no_cube(self, rights, model: str, cube: str) -> dict:
        return {"error": "ModelError", "problem": f"There is no cube '{cube}'.",
                "valid_options": [c for c in _cube_names(self.models[model].model) if rights.sees_cube(model, c)],
                "suggestion": "Use one of the model's cubes."}

    def _server_tool_refusal(self, rights, name: str, args: object) -> Optional[dict]:
        if rights.all:
            return None
        args = args if isinstance(args, dict) else {}
        if name in ("export_model", "copy_to_model"):
            key, refusal = self._pick_for(rights, args.get("model"))
            if refusal:
                return refusal
            if name == "export_model":
                return acc.denied(rights, f"export_model needs admin on model '{key}'") if rights.model(key) < acc.ADMIN else None
            cube = args.get("cube")
            if isinstance(cube, str) and cube and not rights.sees_cube(key, cube):
                return self._no_cube(rights, key, cube)
            to, refusal = self._pick_for(rights, args.get("to_model"))
            if refusal:
                return refusal
            return acc.denied(rights, f"copy_to_model needs admin on model '{to}', the one it copies into") if rights.model(to) < acc.ADMIN else None
        if ACCESS.get(name, "server") == "server":
            return acc.denied(rights, f"{name} needs a server admin")
        return None

    def _sandbox_reach(self, model: str, sandbox: str):
        """(cubes written, changes structure, owner) of a sandbox named by id or by its one name."""
        api = self.models[model]
        sb = api.sandboxes.get(sandbox)
        if sb is None:
            named = [x for x in api.sandboxes.values() if normalise(x.name) == normalise(sandbox)]
            sb = named[0] if len(named) == 1 else None
        if sb is None:
            return None
        cubes = []
        for k in sb.writes:
            c = k[0] if isinstance(k[0], str) else list(api.model.cubes)[k[0]]
            if c not in cubes:
                cubes.append(c)
        order = list(api.model.cubes)
        cubes.sort(key=lambda c: order.index(c) if c in order else len(order))
        return cubes, bool(sb.structure), self.owners.get((model, sb.id), "")

    def _maintains(self, rights, model: str, dimension: str) -> bool:
        """hub.rs maintains: whether one of the caller's roles has a right of maintain on the
        dimension in the committed model (security step 5b)."""
        roles = {normalise(r) for r, _ in rights.roles_in(model, [])}
        grants = next((g for n, g in self.models[model].model.grants.items() if normalise(n) == normalise(dimension)), [])
        return any(isinstance(g, dict) and normalise(str(g.get("role", ""))) in roles and g.get("right") == "maintain"
                   and not any(k in g for k in ("element", "subset", "attribute")) for g in grants)

    def _maintain_only(self, rights, model: str, ops: List[dict]) -> bool:
        """hub.rs maintain_only: whether every structure operation of a sandbox changes elements of
        a dimension the caller maintains (step 5b)."""
        def dim_of(op: dict) -> Optional[str]:
            kind = op.get("op")
            if kind in MAINTAIN_OPS:
                return op.get("dimension")
            if kind in ("rename", "relink") and op.get("kind") == "element":
                return op.get("dimension")
            target = op.get("target") if kind == "set_metadata" else None
            if isinstance(target, dict) and set(target) == {"dimension", "element"}:
                return target["dimension"]
            return None
        dims = [dim_of(op) for op in ops]
        return bool(ops) and all(isinstance(d, str) and self._maintains(rights, model, d) for d in dims)

    def _structure_ops(self, model: str, sandbox: str) -> List[dict]:
        api = self.models[model]
        sb = api.sandboxes.get(sandbox)
        if sb is None:
            named = [x for x in api.sandboxes.values() if normalise(x.name) == normalise(sandbox)]
            sb = named[0] if len(named) == 1 else None
        return list(sb.structure) if sb is not None else []

    def _access_refusal(self, rights, model: str, tool: str, args: object) -> Optional[dict]:
        if rights.all:
            return None
        args = args if isinstance(args, dict) else {}
        if tool == "batch":
            for k, c in enumerate(args.get("calls") or []):
                if not isinstance(c, dict):
                    continue
                r = self._access_refusal(rights, model, c.get("tool") if isinstance(c.get("tool"), str) else "", c.get("arguments") or {})
                if r:
                    r["problem"] = f"Call {k + 1}: {r['problem']}"
                    return r
            return None
        cls = ACCESS.get(tool, "server")
        if cls == "anyone":  # guide; a batch refuses it as a tool it does not take
            return None
        if tool == "export":
            cube = args.get("name") if args.get("what") in ("cube", "rules") and isinstance(args.get("name"), str) else None
        else:
            cube = args.get("cube") if isinstance(args.get("cube"), str) and args.get("cube") else None
        if cube is not None and not rights.sees_cube(model, cube):
            return self._no_cube(rights, model, cube)
        writes_file = tool == "export" and args.get("file") is not None
        reverts = tool == "create_sandbox" and args.get("revert_version") is not None
        if cls == "server":
            return acc.denied(rights, f"{tool} needs a server admin")
        needs = {"admin": acc.ADMIN, "write": acc.WRITE, "read": acc.WRITE if writes_file else acc.READ}[cls]
        if reverts:
            needs = acc.ADMIN
        maintain = (needs == acc.ADMIN and not reverts and rights.model(model) < acc.ADMIN and rights.anywhere(model) >= acc.WRITE
                    and (d := maintain_dimension(tool, args)) is not None and self._maintains(rights, model, d))
        if maintain:  # step 5b: a right of maintain on the dimension lets a writer change its elements
            needs = acc.WRITE
        if private_save(tool, args):  # step 5d: a private subset is its owner's, saved with read on the model
            needs = acc.READ
        if needs == acc.ADMIN:
            has, on = rights.model(model), f"model '{model}'"
        elif cube is not None:
            has, on = rights.cube(model, cube), f"cube '{cube}' of model '{model}'"
        elif needs == acc.WRITE:
            has, on = rights.anywhere(model), f"model '{model}' or one of its cubes"
        else:
            has, on = rights.anywhere(model), f"model '{model}'"
        if has < needs:
            what = "create_sandbox with revert_version" if reverts else tool
            return acc.denied(rights, f"{what} needs {acc.RIGHTS[needs]} on {on}; this principal has {acc.RIGHTS[has]}")
        for key in ("sandbox", "from_sandbox", "against"):
            given = args.get(key)
            reach = self._sandbox_reach(model, given) if isinstance(given, str) and given else None
            if reach is None:
                continue
            cubes, structure, owner = reach
            admin = rights.model(model) == acc.ADMIN
            # A model admin may also read, check, commit or discard it; only its owner writes into it.
            if owner.lower() != rights.principal.lower() and not (admin and self._admin_may_use(tool)):
                why = "only its owner writes into it" if admin else "only its owner and a model admin use it"
                return acc.denied(rights, f"Sandbox '{given}' belongs to '{owner}': {why}")
            if tool == "commit_sandbox":
                if structure and not admin and not self._maintain_only(rights, model, self._structure_ops(model, given)):
                    return acc.denied(rights, f"The sandbox changes the structure of model '{model}', so committing it needs admin there")
                low = next((c for c in cubes if rights.cube(model, c) < acc.WRITE), None)
                if low is not None:
                    return acc.denied(rights, f"The sandbox writes cells of cube '{low}', and committing them needs write there; "
                                              f"this principal has {acc.RIGHTS[rights.cube(model, low)]}")
        return None

    def _admin_may_use(self, tool: str) -> bool:
        """A model admin on a sandbox someone else opened: reads, checks, commits, discards or
        copies it, not a write into it."""
        return ACCESS.get(tool) == "read" or tool in (
            "diff_sandbox", "validate_sandbox", "refresh_sandbox", "commit_sandbox", "discard_sandbox", "create_sandbox")

    def _reads_link_source(self, rights, model: str, link: str) -> bool:
        """hub.rs reads_link_source: whether the caller may read the cube link `link` of `model`
        reads (step 5c): rights on it, and some such role with no dimension of it hidden by a
        right of none there."""
        found = next((x for n, x in getattr(self.models[model].model, "links", {}).items() if normalise(n) == normalise(link)), None)
        src = next((k for k in self.models if found is not None and normalise(k) == normalise(found.model)), None)
        if src is None:
            return False
        cube = next((c for n, c in self.models[src].model.cubes.items() if normalise(n) == normalise(found.cube)), None)
        if cube is None or not rights.sees_cube(src, cube.name):
            return False
        if rights.all or rights.server_admin:
            return True
        grants = {normalise(d): g for d, g in self.models[src].model.grants.items()}
        for role, hidden in rights.roles_in(src, [cube.name]):
            if hidden:
                continue
            if not any(isinstance(g, dict) and normalise(str(g.get("role", ""))) == normalise(role) and g.get("right") == "none"
                       and not any(k in g for k in ("element", "subset", "attribute"))
                       for d in cube.dims for g in grants.get(normalise(d.name), [])):
                return True
        return False

    def _filter_answer(self, rights, model: str, tool: str, answer: tuple) -> tuple:
        result, is_error = answer
        if rights.all or is_error or tool not in ("describe_model", "explain_cell", "activity") or not isinstance(result, dict):
            return answer
        sees = lambda c: not isinstance(c, str) or rights.sees_cube(model, c)  # noqa: E731
        if tool == "describe_model":
            if isinstance(result.get("cubes"), list):
                result["cubes"] = [c for c in result["cubes"] if sees(c.get("name"))]
                for c in result["cubes"]:  # step 5c: a link's definition only to a reader of its source
                    if isinstance(c.get("link"), dict) and not self._reads_link_source(rights, model, str(c.get("name"))):
                        c["link"] = {"note": LINK_HIDDEN}
            if isinstance(result.get("document"), dict) and isinstance(result["document"].get("cubes"), list):
                result["document"]["cubes"] = [c for c in result["document"]["cubes"] if sees(c.get("name"))]
            if rights.model(model) < acc.ADMIN and isinstance(result.get("open_sandboxes"), list):
                api = self.models[model]
                mine = set()
                for sid, sb in api.sandboxes.items():
                    if self.owners.get((model, sid), "").lower() == rights.principal.lower():
                        mine.update([sid, sb.name])
                result["open_sandboxes"] = [s for s in result["open_sandboxes"]
                                            if (s if isinstance(s, str) else s.get("id")) in mine or (isinstance(s, dict) and s.get("name") and s["name"] in mine)]
        elif tool == "explain_cell":
            hidden = 0
            for key in ("inputs", "top_contributors"):
                if isinstance(result.get(key), list):
                    before = len(result[key])
                    result[key] = [x for x in result[key] if sees(x.get("cube"))]
                    if key == "inputs":
                        hidden += before - len(result[key])
            if hidden:
                result["inputs_you_cannot_read"] = result.get("inputs_you_cannot_read", 0) + hidden
        else:
            for c in result.get("commits") or []:
                if isinstance(c.get("cells"), list):
                    c["cells"] = [x for x in c["cells"] if sees(x.get("cube"))]
        return result, is_error

    def _pick(self, given: object) -> tuple:
        """(the model's name, None), or (None, the refusal)."""
        names = list(self.models)
        if given in (None, ""):
            if len(names) == 1:
                return names[0], None
            return None, {"error": "ApiError", "problem": f"This server holds {len(names)} models; say which with model.",
                          "valid_options": names, "suggestion": f"Pass model, e.g. \"{names[0]}\"; describe_model without model lists them."}
        if isinstance(given, str):
            for n in names:
                if normalise(n) == normalise(given):
                    return n, None
        shown = f"'{given}'" if isinstance(given, str) else repr(given)
        return None, {"error": "ApiError", "problem": f"There is no model {shown}.", "valid_options": names,
                      "suggestion": "describe_model without model lists the models; create_model makes one."}

    def _listing(self, rights=None) -> dict:
        """The models, each with its rules and the links it reads (the map in one call, roadmap 0.2
        item 8). A link the caller may not read, or from a model or cube it may not read, is
        counted in links_not_shown, never named."""
        def entry(n, a):
            cubes = [c for c in a.model.cubes.values() if not c.deleted]
            shown, hidden = [], 0
            for c in cubes:
                if c.kind != "link" or not c.of or "::" not in c.of:
                    continue
                src, cube = c.of.split("::", 1)
                src = next((m for m in self.models if normalise(m) == normalise(src)), src)
                if rights is None or rights.all or (rights.sees_cube(n, c.name) and rights.sees_model(src) and rights.sees_cube(src, cube)):
                    shown.append({"link": c.name, "from_model": src, "from_cube": cube})
                else:
                    hidden += 1
            return {"name": n, "description": a.model.description, "version": a.version,
                    "cubes": sum(1 for c in cubes if c.kind == "model"), "rules": sum(len(c.rules) for c in cubes if c.kind == "model"),
                    "links": shown, "open_sandboxes": len(a.sandboxes), **({"links_not_shown": hidden} if hidden else {})}
        return {"models": [entry(n, a) for n, a in self.models.items()],
                "note": "This server holds several models: pass model to every tool, e.g. describe_model with model. "
                        "links are what each model reads from others: from_model and from_cube."}

    def _model_call(self, name: str, args: dict) -> tuple:
        try:
            if not isinstance(args, dict):
                raise TypeError(f"{name}() argument after ** must be a mapping")
            return getattr(self, name)(**args), False
        except NiisaError as exc:
            return json.loads(_dumps(exc.to_dict())), True
        except TypeError as exc:
            schema = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
            return {"error": "ArgumentError", "problem": argument_problem(name, exc), "valid_options": list(schema["properties"]),
                    "suggestion": f"Call {name} with only these arguments; required: {', '.join(schema['required']) or 'none'}."}, True

    def _check_name(self, name: object, keep: Optional[str] = None) -> str:
        if not isinstance(name, str) or not MODEL_NAME.fullmatch(name) or name.endswith((" ", ".")):
            raise ApiError(f"{name!r} cannot name a model: use 1 to 64 letters, digits, spaces, '.', '-' or '_', "
                           "starting with a letter or digit and not ending with a space or '.'.", None,
                           'Choose a name such as "Sales Plan 2027".')
        taken = next((n for n in self.models if normalise(n) == normalise(name) and n != keep), None)
        if taken is not None:
            raise ApiError(f"There is already a model '{taken}'.", list(self.models), "Choose another name.")
        return name

    def create_model(self, name: object, description: object = None) -> dict:
        """An empty model in the models folder."""
        if not self.folder:
            raise ApiError("This server serves one model, so it cannot create others.", None,
                           "Start niisa with --models FOLDER to hold several models and create them through MCP.")
        self._check_name(name)
        if description is not None and not isinstance(description, str):
            raise ApiError(f"description must be text, not {description!r}.", None, "Give the description as a string.")
        doc = {"format": 1, "name": name, **({"description": description} if description else {}), "dimensions": [], "cubes": []}
        self.models[name] = self._new_api(doc)
        return {"model": name, "created": True, "models": list(self.models),
                "note": "An empty model. Build it in a sandbox: create_sandbox with model, add_dimension and add_cube, then commit_sandbox."}

    def _new_api(self, doc: dict) -> Api:
        return Api(Model.from_dict(doc), {})

    def delete_model(self, model: object) -> dict:
        """Move a model to the trash (8b): refused while other models' links read it, while it
        has open sandboxes, or when it is the server's last model. restore_model brings it back."""
        if not self.folder:
            raise ApiError("This server serves one model, so it cannot delete it.", None, "Start niisa with --models FOLDER to hold several models.")
        if model in (None, ""):
            raise ApiError("delete_model needs the model to delete.", list(self.models), "Name it with model.")
        key, refusal = self._pick(model)
        if refusal:
            raise ApiError(refusal["problem"], refusal["valid_options"], refusal["suggestion"])
        if self._reads(key):
            raise ApiError(f"Model '{key}' is read by links in other models, so it cannot be deleted yet.", self._reads(key),
                           "Delete those links first (delete_link in each reading model), then delete it.")
        api = self.models[key]
        if api.sandboxes:
            ids = list(api.sandboxes)
            raise ApiError(f"Model '{key}' has {len(ids)} open sandbox{'es' if len(ids) != 1 else ''}; delete it when none are open.", ids,
                           "Commit or discard them first.")
        if len(self.models) == 1:
            raise ApiError(f"'{key}' is the server's only model.", [key], "A server keeps at least one model.")
        if key in self.trash:
            raise ApiError(f"The trash already holds a model '{key}'.", list(self.trash), "Restore it, or rename this model first.")
        self.trash[key] = self.models.pop(key)
        return {"model": key, "deleted": True, "models": list(self.models), "trash": list(self.trash),
                "note": "Moved to the trash with its data and history; restore_model brings it back."}

    def restore_model(self, model: object) -> dict:
        """Bring a deleted model back from the trash (8b)."""
        if not self.folder:
            raise ApiError("This server serves one model, so it has no trash.", None, "Start niisa with --models FOLDER to hold several models.")
        key = next((n for n in self.trash if isinstance(model, str) and normalise(n) == normalise(model)), None)
        if key is None:
            raise ApiError(f"The trash holds no model '{model}'.", list(self.trash) or ["(the trash is empty)"], "Name a model delete_model moved to the trash.")
        if any(normalise(n) == normalise(key) for n in self.models):
            raise ApiError(f"There is a model '{key}' again, so the deleted one cannot come back under that name.", list(self.models),
                           "Rename the model that has the name now (rename_model), then restore.")
        self.models[key] = self.trash.pop(key)
        return {"model": key, "restored": True, "models": list(self.models)}

    PACKAGE = ".niisa.tar.gz"

    def _package_file(self, file: object, tool: str) -> Optional[str]:
        if file is None:
            return None
        if isinstance(file, str) and safe_name(file) and "/" not in file and "\\" not in file \
                and file.lower().endswith(self.PACKAGE) and len(file) > len(self.PACKAGE):
            return file
        where = ", in the models folder's packages folder" if tool == "import_model" else ""
        raise ApiError(f"{file!r} cannot name a model package.", None,
                       f'Give a file name ending in {self.PACKAGE}, such as "Sales{self.PACKAGE}"{where}.')

    def export_model(self, model: object = None, file: object = None) -> dict:
        """Model packages (roadmap, Nov 30): the committed model, without its history or open
        sandboxes, as one file in the packages folder (engine/src/package.rs)."""
        if not self.folder:
            raise ApiError("This server serves one model, so it has no packages folder.", None,
                           "Start niisa with --models FOLDER; or copy the model with niisa model ENGINE_DIR --out DIR.")
        key, refusal = self._pick(model)
        if refusal:
            raise ApiError(refusal["problem"], refusal["valid_options"], refusal["suggestion"])
        api = self.models[key]
        name = self._package_file(file, "export_model") or f"{key} v{api.version}{self.PACKAGE}"
        if name in self.packages:
            raise ApiError(f"The packages folder already holds '{name}'.", None, "Give another file name with file, or move that file away.")
        doc = copy.deepcopy(api.document)
        for dim in doc.get("dimensions") or []:  # attribute values travel as the attribute cube's cells (niisa model)
            if isinstance(dim, dict) and dim.get("attributes") and isinstance(dim.get("elements"), dict):
                for meta in dim["elements"].values():
                    if isinstance(meta, dict):
                        meta.pop("attributes", None)
        self.packages[name] = {"model": key, "version": api.version, "document": doc,
                               "data": copy.deepcopy(api.base.input_cells())}
        out = {"model": key, "file": name, "folder": "packages", "version": api.version,
               "note": "The model's structure and committed input cells, without its history or open sandboxes. "
                       "Give the file to someone: they put it in their models folder's packages folder and call import_model."}
        links = sorted({l.model for l in getattr(api.model, "links", {}).values()})
        if links:
            out["links_read"] = links
            out["note"] += (f" Its links read other models ({', '.join(links)}), which are not in the package: "
                            "the link cubes keep the values they had until those models are there too.")
        return out

    def import_model(self, file: object, name: object = None) -> dict:
        """A model package (export_model) as a new model."""
        if not self.folder:
            raise ApiError("This server serves one model, so it cannot import others.", None,
                           "Start niisa with --models FOLDER to hold several models.")
        listed = sorted(self.packages) or ["(the packages folder is empty)"]
        given = self._package_file(file, "import_model")
        if given is None:
            raise ApiError("import_model needs file, the package to import.", listed, "Name one of the packages folder's files.")
        if given not in self.packages:
            raise ApiError(f"The packages folder holds no '{given}'.", listed,
                           "Put the file in the models folder's packages folder first, or name one that is there.")
        if name is not None:
            self._check_name(name)
        package = self.packages[given]
        key = self._check_name(package["model"] if name is None else name)
        doc = copy.deepcopy(package["document"])
        doc["name"] = key
        self.models[key] = Api(Model.from_dict(doc), copy.deepcopy(package["data"]))
        out = {"model": key, "imported": True, "file": given, "from_model": package["model"], "from_version": package["version"],
               "models": list(self.models), "note": "A new model holding the package's structure and input cells; its history starts here."}
        missing = sorted({l.model for l in getattr(self.models[key].model, "links", {}).values()
                          if not any(normalise(n) == normalise(l.model) for n in self.models)})
        if missing:
            out["links_without_source"] = missing
            out["note"] += (f" Its links read models this server does not hold ({', '.join(missing)}): "
                            "their link cubes keep the values they were exported with.")
        return out

    def rename_model(self, model: object, name: object) -> dict:
        if model in (None, ""):
            raise ApiError("rename_model needs the model to rename.", list(self.models), "Name it with model.")
        key, refusal = self._pick(model)
        if refusal:
            raise ApiError(refusal["problem"], refusal["valid_options"], refusal["suggestion"])
        api = self.models[key]
        self._check_name(name, keep=key)
        if self._reads(key):
            raise ApiError(f"Model '{key}' is read by links in other models, so it cannot be renamed yet.", self._reads(key),
                           "Change those links first; renaming a model a link reads comes with 8b.")
        if api.sandboxes:
            ids = list(api.sandboxes)
            raise ApiError(f"Model '{key}' has {len(ids)} open sandbox{'es' if len(ids) != 1 else ''}; rename it when none are open.", ids,
                           "Commit or discard them first.")
        self._renamed(key, name)
        api.model.name = name
        if api.document is not None:
            api.document["name"] = name
        self.models = {(name if n == key else n): a for n, a in self.models.items()}
        return {"model": name, "was": key, "models": list(self.models)}

    def copy_to_model(self, model: object, to_model: object, dimension: object = None, cube: object = None, data: object = True) -> dict:
        """Copy a dimension, or a cube with the dimensions the target lacks, and their input cells,
        into another model, in a new sandbox there; nothing stays behind if a step is refused."""
        names = list(self.models)
        src, dst = self._needed(model, "model", "the model to copy from"), self._needed(to_model, "to_model", "the model to copy into")
        if src == dst:
            raise ApiError(f"model and to_model both name '{src}'.", names, "Copy into another model; within a model, use add_dimension or add_cube.")
        dimension, cube = (None if x == "" else x for x in (dimension, cube))
        if (dimension is None) == (cube is None):
            raise ApiError("copy_to_model copies a dimension or a cube: give one of them.", ["dimension", "cube"],
                           "Name the dimension, or the cube (its dimensions come along).")
        if not isinstance(data, bool):
            raise ApiError(f"data must be true or false, not {data!r}.", None, "Leave data out to copy the values too.")
        source, target = self.models[src], self.models[dst]
        sdoc = self._tool(source, "describe_model", {"document": True})["document"]
        tdoc = self._tool(target, "describe_model", {"document": True})["document"]
        kind, wanted = ("dimension", dimension) if dimension is not None else ("cube", cube)
        pool = sdoc.get("dimensions" if kind == "dimension" else "cubes", [])
        found = next((x for x in pool if isinstance(wanted, str) and normalise(x["name"]) == normalise(wanted)), None)
        if found is None:
            shown = f"'{wanted}'" if isinstance(wanted, str) else repr(wanted)
            raise ApiError(f"Model '{src}' has no {kind} {shown}.", [x["name"] for x in pool], "describe_model with model lists them.")
        if any(normalise(x["name"]) == normalise(found["name"]) for x in tdoc.get(kind + "s", [])):
            raise ApiError(f"Model '{dst}' already has a {kind} '{found['name']}'.", None,
                           "Rename one of them first" + (", or copy a cube that uses it." if kind == "dimension" else "."))
        have = {normalise(x["name"]) for x in tdoc.get("dimensions", [])}
        dims = [found] if kind == "dimension" else [d for n in found["dimensions"] for d in sdoc.get("dimensions", [])
                                                     if normalise(d["name"]) == normalise(n) and normalise(n) not in have]
        # Subsets that read cubes: kept when the target has those cubes, saved after the cube when
        # they read the cube copied, else left out.
        there = {normalise(x["name"]) for x in tdoc.get("cubes", [])}
        copied = {normalise(found["name"])} if kind == "cube" else set()
        later, left_out, plain = [], [], []
        for d in dims:
            d = copy.deepcopy(d)
            for sname, spec in list((d.get("subsets") or {}).items()):
                reads = {normalise(x) for x in _cubes_read(spec)}
                if reads <= there:
                    continue
                if reads <= there | copied:
                    later.append(("save_subset", {"dimension": d["name"], "name": sname, "definition": spec}))
                else:
                    left_out.append(f"{d['name']}: {sname}")
                del d["subsets"][sname]
            if "subsets" in d and not d["subsets"]:
                del d["subsets"]
            plain.append(d)
        steps = [("add_dimension", {"dimension": d}) for d in plain] + ([("add_cube", {"cube": found})] if kind == "cube" else []) + later
        cells = 0
        if data:
            cubes = ([found["name"]] if kind == "cube" else []) + [attribute_cube_name(d["name"]) for d in dims if d.get("attributes")]
            for c in cubes:
                values = self._inputs(source, c)
                cells += len(values)
                steps += [("write_cells", {"cube": c, "cells": values[i:i + 1000]}) for i in range(0, len(values), 1000)]
            if cells > COPY_CELLS:
                raise ApiError(f"This copy has {cells} cells; copy_to_model copies at most {COPY_CELLS}.", None,
                               "Copy without data (data: false), then load the values with load_data.")
        sid = self._tool(target, "create_sandbox", {"name": f"copy from {src}"})["sandbox"]
        for tool, args in steps:
            answer, err = self._one(tool, {"sandbox": sid, **args}, target)
            if err:
                self._one("discard_sandbox", {"sandbox": sid}, target)
                raise ApiError(f"Copying into '{dst}' stopped at {tool}: {answer['problem']}", answer.get("valid_options"), answer.get("suggestion"))
        return {"copied": kind, "name": found["name"], "from": src, "to": dst, "sandbox": sid,
                "dimensions_added": [d["name"] for d in dims], "cells": cells, **({"subsets_left_out": left_out} if left_out else {}),
                "note": f"In sandbox {sid} of '{dst}': commit_sandbox with model '{dst}' makes it part of the model; discard_sandbox drops it."}

    def _needed(self, given: object, arg: str, what: str) -> str:
        if given in (None, ""):
            raise ApiError(f"copy_to_model needs {arg}, {what}.", list(self.models), f"Name it with {arg}.")
        key, refusal = self._pick(given)
        if refusal:
            raise ApiError(refusal["problem"], refusal["valid_options"], refusal["suggestion"])
        return key

    def _tool(self, api: Api, name: str, args: dict) -> dict:
        answer, err = self._one(name, args, api)
        if err:
            raise ApiError(answer["problem"], answer.get("valid_options"), answer.get("suggestion"))
        return answer

    @staticmethod
    def _inputs(api: Api, cube: str) -> list:
        """A committed cube's input cells by name, in coordinate order, as write_cells takes them."""
        c = api.model.cube(cube)
        leaf = api.base.leaf[c.name]
        return [{"cell": c.names(k), "value": json.loads(_dumps(_out(leaf[k])))} for k in sorted(api.base.inputs[c.name]) if leaf.get(k) is not None]

    def _renamed(self, old: str, new: str) -> None:
        """Hook for a server that keeps models on disk (none in the reference)."""

    def _batch(self, args: dict, model: Optional[str] = None) -> tuple:
        """Several calls in order, as if made one by one; stops at the first refused call (8a.5c).
        Every call works on one model (8a.6b)."""
        model = model or next(iter(self.models))
        extra = [k for k in args if k != "calls"]
        calls = args.get("calls")
        if extra or not isinstance(calls, list):
            problem = (f"batch() got an unexpected keyword argument '{extra[0]}'" if extra
                       else "batch() missing 1 required positional argument: 'calls'" if calls is None
                       else "batch's calls must be a list of {\"tool\": ..., \"arguments\": {...}}.")
            return {"error": "ArgumentError", "problem": problem, "valid_options": ["calls"],
                    "suggestion": "Call batch with only these arguments; required: calls."}, True
        if not calls or len(calls) > BATCH_CALLS:
            return {"error": "ApiError", "problem": f"batch takes 1 to {BATCH_CALLS} calls, not {len(calls)}.", "valid_options": [],
                    "suggestion": "Split the calls into several batches."}, True
        results, last_context = [], None
        for i, call in enumerate(calls):
            names = [t["name"] for t in TOOLS if t["name"] not in ("batch", "guide")]
            shaped = isinstance(call, dict) and set(call) <= {"tool", "arguments"} and isinstance(call.get("arguments", {}), dict)
            tool = call.get("tool") if shaped else None
            if not shaped or tool not in names:
                problem = (f"Call {i + 1} is not a {{\"tool\": ..., \"arguments\": {{...}}}} object." if not shaped
                           else f"Call {i + 1} has no tool name." if not isinstance(tool, str)
                           else f"Call {i + 1} names no tool niisa has: '{tool}'.")
                result, is_error = {"error": "ArgumentError", "problem": problem, "valid_options": names,
                                    "suggestion": "Name one of these tools; batch cannot hold another batch."}, True
            else:
                inner = dict(call.get("arguments") or {})
                named = inner.pop("model", None)
                if named not in (None, "") and (not isinstance(named, str) or normalise(named) != normalise(model)):
                    shown = f"'{named}'" if isinstance(named, str) else repr(named)
                    result, is_error = {"error": "ApiError", "problem": f"Call {i + 1} names model {shown}; a batch works on one model, '{model}'.",
                                        "valid_options": [model], "suggestion": "Put calls for another model in a batch of their own."}, True
                else:
                    result, is_error = self._one(tool, inner, self.models[model])
            if not is_error and isinstance(result, dict) and "context" in result:
                if result["context"] == last_context:
                    result = {k: v for k, v in result.items() if k != "context"}
                else:
                    last_context = result["context"]
            results.append({"tool": tool, ("error" if is_error else "result"): result})
            if is_error:
                return {"results": results, "completed": i, "not_run": len(calls) - i - 1,
                        "note": f"Call {i + 1} was refused; the calls before it took effect and the rest did not run."}, True
        return {"results": results, "completed": len(calls)}, False

    # ----- links between models (4b.5) -------------------------------------------------------
    def _source(self, reader: str, link) -> str:
        key = next((n for n in self.models if normalise(n) == normalise(link.model)), None)
        if key is None:
            raise ApiError(f"Link '{link.name}' of model '{reader}' reads model '{link.model}', which this server does not hold.",
                           list(self.models), "Serve the models together (a models folder), or fix the link's model.")
        return key

    def _link_order(self) -> List[str]:
        """The models, each after the models its links read where that can be (models may read
        each other; check_models_cycles refuses only rules that loop)."""
        reads = {n: [self._source(n, l) for l in getattr(a.model, "links", {}).values()] for n, a in self.models.items()}
        order: List[str] = []
        state: Dict[str, int] = {}

        def visit(n: str) -> None:
            if state.get(n):
                return
            state[n] = 1
            for m in reads[n]:
                visit(m)
            state[n] = 2
            order.append(n)

        for n in self.models:
            visit(n)
        return order

    def fill_links(self) -> None:
        """Bring every link cube up to date with its source's base (filled where the source or
        the reading model changed since, or where a fill changed the source's cells), writing only
        the cells that differ; again until nothing changes, since models may read each other."""
        from .links import check_link, link_cells
        gen = self.__dict__.setdefault("_fill_gen", {})  # model -> how many fills changed its cells
        passes = 2 + sum(len(getattr(a.model, "links", {})) for a in self.models.values())
        for _ in range(passes):
            wrote = False
            for reader in self._link_order():
                api = self.models[reader]
                for link in getattr(api.model, "links", {}).values():
                    key = self._source(reader, link)
                    source = self.models[key]
                    stamp = (api.version, id(api.model), source.version, id(source.model), id(source.base), gen.get(key, 0))
                    if self._filled.get((reader, link.name)) == stamp:
                        continue
                    cube = api.model.cubes[link.name]
                    cells = link_cells(link, check_link(link, source.model), cube, source.base, source.model)
                    engine = api.base
                    written = []
                    cube.filling = True
                    try:
                        for coord in sorted(set(engine.leaf[cube.name]) - set(cells)):
                            engine.write(cube.name, coord, None)
                            written.append(coord)
                        for coord, value in sorted(cells.items()):
                            if engine.leaf[cube.name].get(coord) != value:
                                engine.write(cube.name, coord, value)
                                written.append(coord)
                    finally:
                        cube.filling = False
                    self._filled[(reader, link.name)] = stamp
                    changed = bool(written)
                    if changed:
                        api.note_cells_changed({cube.name: written})
                        gen[reader] = gen.get(reader, 0) + 1
                        api.filled_since.update(api.sandboxes)  # their bases moved with no new version
                        wrote = True
            if not wrote:
                return
        print(f"links did not settle after {passes} passes", file=getattr(self, "log", sys.stderr))

    def _reads(self, key: str) -> List[str]:
        """The links of other models that read model key, as 'model: link'."""
        return [f"{n}: {l.name}" for n, a in self.models.items() for l in getattr(a.model, "links", {}).values()
                if normalise(l.model) == normalise(key) and n != key]

    def _links_follow(self, api: Api, renames: List[dict]) -> List[dict]:
        """8b.1: after model api commits renames, each other model whose links read what they
        renamed commits relink operations; what each did, for the commit's answer."""
        from .renames import relink_ops
        key = next(n for n, a in self.models.items() if a is api)
        out = []
        for n, other in self.models.items():
            if n == key or other.document is None:
                continue
            ops = relink_ops(other.document.get("links"), key, renames)
            if not ops:
                continue
            done = other.follow_renames(key, ops)
            out.append({"model": n, "version": done.get("version"), "links": sorted({op["link"] for op in ops})})
        return out

    def _link_problem(self, api: Api, spec: object) -> Optional[dict]:
        """8b: what is wrong with a link save_link is given, against its source model (None: nothing)."""
        from .links import check_link
        if not isinstance(spec, dict) or not isinstance(spec.get("model"), str):
            return None  # save_link itself explains the shape
        key = next(n for n, a in self.models.items() if a is api)
        source = next((n for n in self.models if normalise(n) == normalise(spec["model"])), None)

        def refuse(problem: str, options: list, suggestion: str) -> dict:
            return {"error": "StructureError", "problem": problem, "valid_options": options, "suggestion": suggestion}

        if source is None:
            return refuse(f"There is no model '{spec['model']}' on this server.", [n for n in self.models if n != key],
                          "Name another model this server holds as the link's model.")
        if source == key:
            return refuse("A link reads another model; this one names its own.", [n for n in self.models if n != key],
                          "Read this model's cubes with Cube![...] in a rule instead.")
        from .links import Link, Source
        sources = {}
        for k, v in (spec.get("map") or {}).items() if isinstance(spec.get("map"), dict) else []:
            if isinstance(v, str):
                sources[str(k)] = Source(v)
            elif isinstance(v, dict) and isinstance(v.get("dimension"), str):
                sources[str(k)] = Source(v["dimension"], v.get("attribute"))
            else:
                return None  # the model's compile explains a malformed map
        pins = spec.get("pins") or {}
        if not isinstance(spec.get("name"), str) or not isinstance(spec.get("cube"), str) or not isinstance(pins, dict):
            return None
        try:
            link = Link(spec["name"], spec["model"], spec["cube"], {str(k): str(v) for k, v in pins.items()}, sources)
            check_link(link, self.models[source].model)
        except NiisaError as exc:
            return {"error": type(exc).__name__, "problem": exc.problem, "valid_options": exc.valid_options, "suggestion": exc.suggestion}
        return None

    def _links_reading_element(self, api: Api, args: dict, tool: str = "delete_element") -> List[str]:
        """8b: other models' links that pin the element a delete_element names (or read the
        cube a delete_cube names), as 'model: link'."""
        from .renames import link_reads
        key = next(n for n, a in self.models.items() if a is api)
        probe = {"kind": "element", "dimension": str(args.get("dimension")), "from": str(args.get("element"))} if tool == "delete_element" \
            else {"kind": "cube", "from": str(args.get("cube"))} if tool == "delete_cube" \
            else {"kind": "attribute", "dimension": str(args.get("dimension")), "from": str(args.get("attribute"))} if tool == "delete_attribute" \
            else {"kind": "dimension", "from": str(args.get("dimension"))}
        out = []
        for n, other in self.models.items():
            if n == key or other.document is None:
                continue
            for link in other.document.get("links") or []:
                if normalise(str(link.get("model"))) == normalise(key) and link_reads(link, probe):
                    out.append(f"{n}: {link.get('name')}")
        return out

    def _one(self, name: str, args: dict, api: Api) -> tuple:
        """One tool call on a model: (answer, is_error); then the links follow what changed."""
        renames: List[dict] = []
        if name == "commit_sandbox" and isinstance(args, dict) and len(self.models) > 1:
            try:  # 8b.1: renames this commit makes, for the links of other models that read them
                sb = api._sandbox(api.resolve_sandbox_names(dict(args)).get("sandbox"))
                renames = [{k: v for k, v in op.items() if k != "was"} for op in sb.structure if op.get("op") == "rename"]
            except NiisaError:
                renames = []
        if name == "save_link" and isinstance(args, dict):
            problem = self._link_problem(api, args.get("link"))
            if problem:
                return problem, True
        if name == "restructure_cube" and isinstance(args, dict) and len(self.models) > 1 and isinstance(args.get("steps"), list) \
                and any(isinstance(s, dict) and ("add" in s or "remove" in s) for s in args["steps"]):
            held = self._links_reading_element(api, args, "delete_cube")
            if held:  # Dec 6: a link maps or pins every dimension of what it reads; following an added one is not built yet
                adds = any(isinstance(s, dict) and "add" in s for s in args["steps"])  # Dec 7: nor a removed one
                return {"error": "StructureError", "problem": f"Links in other models read cube '{args.get('cube')}', so a dimension "
                        f"cannot be {'added to' if adds else 'removed from'} it yet.", "valid_options": held,
                        "suggestion": "Delete those links first, or add the dimension to a copy of the cube (add_cube)." if adds
                        else "Delete those links first, then remove the dimension."}, True
        if name in ("delete_element", "delete_cube", "delete_dimension", "delete_attribute") and isinstance(args, dict) and len(self.models) > 1:
            held = self._links_reading_element(api, args, name)
            if held:
                what = args.get({"delete_element": "element", "delete_cube": "cube", "delete_attribute": "attribute"}.get(name, "dimension"))
                return {"error": "StructureError", "problem": f"Links in other models read '{what}', so it cannot be deleted yet.",
                        "valid_options": held, "suggestion": "Change those links (their pins) first, then delete it."}, True
        peered = name in ("commit_sandbox", "load_dimension", "load_cube", "batch") and len(self.models) > 1
        if peered:
            self._give_peers(api)
        try:
            answer = self._one_call(name, args, api)
        finally:
            if peered:
                api.peers = api.peer_graphs = None
        if name == "create_sandbox" and not answer[1] and isinstance(answer[0].get("sandbox"), str):
            self.owners[(api.model.name, answer[0]["sandbox"])] = self.principal
        if renames and not answer[1]:
            followed = self._links_follow(api, renames)
            if followed:
                answer[0]["links_followed"] = followed
        try:
            self.fill_links()
        except NiisaError as exc:
            print(f"links not filled: {exc}", file=self.log)
        if name == "explain_cell" and not answer[1] and getattr(api.model, "links", None):
            self._link_sources(api, answer[0])
        return answer

    def _give_peers(self, api: Api) -> None:
        """For a call that may commit structure: the other models and their rule graphs, so the
        commit can refuse rules that read each other through links in a circle (Api._check_peer_cycles)."""
        from .rules import ModelGraph
        cache = self.__dict__.setdefault("_graphs", {})
        graphs = {}
        for n, other in self.models.items():
            if other is not api:
                if cache.get(n, (None,))[0] is not other.model:
                    cache[n] = (other.model, ModelGraph(other.model))
                graphs[n] = cache[n][1]
        api.peers = [(n, None if a is api else a.model) for n, a in self.models.items()]
        api.peer_graphs = graphs

    def _link_sources(self, api: Api, e: dict) -> None:
        """explain_cell on a model with links: each link cube cell read (and the cell itself, if
        in a link cube) says which source cells it holds ("from")."""
        from .links import check_link, link_sources
        links = {normalise(n): l for n, l in api.model.links.items()}

        def sources(cube_name, cell):
            link = links.get(normalise(cube_name or ""))
            if link is None or not isinstance(cell, dict):
                return None
            source = self.models[self._source(api.model.name, link)]
            cube = api.model.cubes[link.name]
            coord = tuple(d.resolve(cell[d.name]).id for d in cube.dims)
            return link_sources(link, check_link(link, source.model), cube, coord, source.base, source.model)

        try:
            for i in e.get("inputs") or []:
                found = sources(i.get("cube"), i.get("cell"))
                if found is not None:
                    i["from"] = found
            found = sources((e.get("context") or {}).get("cube"), e.get("cell"))
            if found is not None:
                e["linked_from"] = found
        except (NiisaError, KeyError) as exc:
            print(f"link sources not shown: {exc}", file=self.log)

    def _one_call(self, name: str, args: dict, api: Api) -> tuple:
        raw = args
        try:
            if isinstance(args, dict):
                args = api.resolve_sandbox_names(args)
                if name == "rename":  # from and to are Python keywords
                    args = {("old" if k == "from" else "new" if k == "to" else k): v for k, v in args.items()}
                elif name == "move_element":
                    args = {("from_parent" if k == "from" else "to_parent" if k == "to" else k): v for k, v in args.items()}
            if os.environ.get("NIISA_TEST_PANIC") == name:
                raise RuntimeError(f"NIISA_TEST_PANIC: {name}")  # tests: how a bug inside a call is answered
            if isinstance(args, dict):
                args = {k: v for k, v in args.items() if k not in (VIEWER_KEY, ADMIN_KEY, PRINCIPAL_KEY)}  # hub.rs give_roles: never a client's
            # step 5b: a model writer let in by a right of maintain sees, and changes, as its grants allow
            maintain = (ACCESS.get(name) == "admin" and self.viewer_roles is not None and not self.viewer_admin
                        and maintain_dimension(name, raw) is not None)
            roles = self.viewer_roles if ACCESS.get(name) != "admin" or maintain or private_save(name, raw) else None
            # security step 1c: what the caller may see, for this call
            token = VIEWER.set(api.viewer(roles, args.get("sandbox") if isinstance(args, dict) else None, self.viewer_admin,
                                          self.viewer_hidden if roles is not None else None))
            mine = PRINCIPAL.set(self.viewer_principal)  # step 5d: whose private subsets the call sees
            try:
                if maintain:
                    api.maintain_check(name, {k: v for k, v in raw.items() if k not in (VIEWER_KEY, ADMIN_KEY)})
                return json.loads(_dumps(getattr(api, name)(**args))), False
            finally:
                PRINCIPAL.reset(mine)
                VIEWER.reset(token)
        except NiisaError as exc:
            return json.loads(_dumps(exc.to_dict())), True
        except TypeError as exc:
            schema = next(t for t in TOOLS if t["name"] == name)["inputSchema"]
            return {"error": "ArgumentError", "problem": argument_problem(name, exc), "valid_options": list(schema["properties"]),
                    "suggestion": f"Call {name} with only these arguments; required: {', '.join(schema['required']) or 'none'}."}, True
        except Exception as exc:  # a bug inside the call: a tool error, so the client keeps the server and its sandboxes
            return internal_error(str(exc)), True

    def handle(self, message: dict) -> Optional[dict]:
        """One JSON-RPC message in, the response out (None for notifications)."""
        mid = message.get("id")
        method = message.get("method")
        if mid is None:  # notification, e.g. notifications/initialized
            return None
        try:
            if method not in self.handlers:
                raise _RpcError(-32601, f"Method not found: {method}")
            return {"jsonrpc": "2.0", "id": mid, "result": self.handlers[method](message.get("params") or {})}
        except _RpcError as exc:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": exc.code, "message": exc.message}}
        except Exception as exc:  # noqa: BLE001 - report, keep serving
            print(f"internal error in {method}: {exc!r}", file=self.log)
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"Internal error: {exc}"}}

    def serve(self, stdin: IO = sys.stdin, stdout: IO = sys.stdout) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError as exc:
                response: Optional[dict] = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            else:
                response = self.handle(message)
            if response is not None:
                stdout.write(_dumps(response) + "\n")
                stdout.flush()


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def serve(model_dir: str, call_log: Optional[str] = None) -> None:
    call_log = call_log or os.environ.get("NIISA_CALL_LOG")
    model, data = load_model_dir(model_dir)
    api = Api(model, data)
    api.import_dir = Path(model_dir) / "import"
    print(f"niisa MCP server: model '{model.name}' from {model_dir}" + (f", logging calls to {call_log}" if call_log else ""),
          file=sys.stderr)
    Server(api, call_log=call_log).serve()
