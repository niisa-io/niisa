# Rights: what you may see and change, and how to set it up

On a server with access control, every session acts for a **principal**: the token it connected with, or the name the server was started for. A principal has **roles**, and roles have rights. This page says what a limited agent sees, how to work well inside its rights, and how a model admin sets them. The reference site's *Who may do what* page covers principals, tokens and the commands; its *Model format* page has every rule in full (Grants, Rights rules).

## Is access control on?

A models folder without an access store checks nothing: every session has every right, on every model. When that is so, niisa says it when you connect, `list_access` says so, and the other access tools answer `AccessControlOff`. Grants and rights rules saved in a model are kept but not applied until it is turned on.

Turn it on only when the person running the server asks. `create_principal` with `turn_on: true` does it: you become server admin first, so it never locks you out, and from then on a principal the store does not hold may do nothing. Add the other principals (`create_principal`) and give their roles rights (`grant`) next, before they connect. People can do the same with `niisa access on`, or with Turn on in the Explorer's Access tab or in Niisa Control.

## The levels

| Where | Set by | Rights |
|---|---|---|
| A model, or one of its cubes | a server admin: `grant`, or `niisa grant ROLE MODEL[/CUBE] RIGHT` | none, read, write, admin |
| A dimension itself | a model admin: `save_grant` with no element | none (hidden, with every cube that uses it), read, maintain (may change its elements) |
| An attribute | a model admin: `save_grant` with attribute | none (hidden), read |
| An element or a shared subset | a model admin: `save_grant` with element or subset | none, read, write; a grant on a total covers what is under it |
| The cells of a cube, by a rule | a model admin: `save_rights` | the rule gives none, read or write per cell, such as read once a month is closed |

A cell's right is worked out for each of your roles (the lowest of that role's rights over the cell's elements, then its rights rules, which only lower it), then the highest across your roles. A role with no grant in a dimension is not limited by it.

## What you see when rights limit you

- **Hidden things look missing.** A model, cube, dimension, attribute, element or subset you may not read answers the same as a misspelling, in every call; close matches, `valid_options` and `search_elements` list only what you can read. A refusal of a name proves nothing about whether it exists, so do not probe for it.
- **Totals keep their full value.** A total you may read sums every cell under it, those hidden from you included.
- **Cells you may not read** read as `{"access": "none"}`, which is not the same as empty (`null`).
- **Cells you may read but not write:** `read_cells` gives `"access": "read"`, `read_slice` marks the row `read_only` (true, or the columns). `explain_cell` says `access: read` and `read_only_because`: the rights rule, or the grants.
- **Explanations count, never name, what you cannot read:** `inputs_you_cannot_read`, `contributors_you_cannot_read`. Activity, diffs and refreshes count others' changes you cannot read (`structure_you_cannot_read`), and the model list (`describe_model` without model) counts links from a model or cube you cannot read (`links_not_shown`).
- **Definitions:** the text of a rule that reads something hidden from you, a subset defined on something hidden, and a link from a cube you cannot read are not shown; a note says why.
- **Writes:** `write_cells`, spreads, `copy_slice` and `load_data` refuse cells you may not write, naming the rights rule when one decides it (`load_data` lists such rows as refused, "a cell you may not write"). `commit_sandbox` checks every written cell again, so a commit can be refused if rights changed meanwhile.
- **Replays are your own:** an `op_id` you give is yours; another principal's `op_id` is a new call for you.

Working well inside your rights: read the slice you were given, check `access` before planning writes into it, and when a write is refused, leave those cells out rather than retrying. Ask the manager or a model admin if a cell you need is read only.

## Your own subsets

Any principal that may read a model saves a **private subset** with `save_subset` and `"scope": "private"` in its definition, with no sandbox; it is committed at once and only you see it, under the name you gave (a private name may not be a shared subset's). Delete it the same way with `delete: true`.

## Setting rights up (model admins)

1. Grants and rights rules change in a sandbox, like structure: `save_grant`, `save_rights`, then `commit_sandbox`. They follow elements and attributes through renames.
2. Give each worker's role write on its slice, such as its region's total, and leave the rest to read, or none where it must stay hidden. Roles of the same principal combine, so a planner who is also an auditor gets the higher right on each cell.
3. Lock data with a rights rule rather than by moving grants about: `{"role": "Planners", "cube": "Finance", "slice": {"Version": "Budget"}, "rule": "if(Status![Closed] = 1, \"read\", \"write\")", "deciders": ["Close managers"]}`. The rule reads committed cells only; only model admins and the deciders may write the cells it reads.
4. Check before you commit: `check_rights` shows each role's right on a dimension's elements and the grant that decides each. `describe_model` lists the rights rules, with the dimensions each varies over, to model admins.
5. People oversee it in the Explorer: a model's Security tab shows its grants, its rights rules, and a view as any role.

The same rights apply to every way in: MCP, the local socket, and the REST API (`POST /v1/tools/{tool}`), where a refusal for a missing right answers HTTP 403.

Rights never slow a caller they do not limit: a principal with no grants and no rights rules in a model reads and writes at full speed.
