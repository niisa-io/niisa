# Who may do what: principals, rights and tokens

A models folder with an **access store** checks every call against the caller's rights. `niisa init` makes one, with you as server admin and a first token. A folder without a store checks nothing: whoever starts the server has every right, and so does every agent connected to it. [SECURITY.md](../SECURITY.md) has the trust model: what this protects against, and what it does not.

## Turning it on

A models folder with no store has **access control off**. niisa says so: in what every agent is told when it connects, in `list_access`, in the Explorer's Access tab and on each model's Security tab, and in Niisa Control. Grants and rights rules saved in models are kept but not applied.

Any of these turns it on, with the person running the server (the operating-system user it runs as) as server admin:

- `niisa access on` (`--admin NAME` names someone else);
- **Turn on access control** in the Explorer's Access tab, or **Turn on** in Niisa Control;
- an agent of that person, with `create_principal` and `turn_on: true` (the caller becomes server admin).

The first change that makes the store always keeps whoever made it as server admin, so turning it on never locks that person out, even with `niisa principal OTHER` or `niisa grant` as the first command. From then on, every session is checked, local ones too: add the other principals and give their roles rights before they connect. `niisa access off` turns it off again: the store and its log are moved aside to `access.off-<time>`, kept, and moving the folder back to `access` restores them.

## The access store

`access/access.json` in the models folder holds the principals, their roles and the grants. Every change to it is appended to `access/log.jsonl`: who, when, what, before and after. Only the user who owns it can read it. A running server reads it again on its next call, so a change takes effect at once, with or without a server running. A store that cannot be read refuses every call (`AccessStoreBroken`) until it is fixed. So does one that is missing while `access/log.jsonl` says there was one: restore it from a backup, or save the `after` of the log's last line as `access.json`.

## Principals and roles

- A **principal** is a name (`forecast-agent`, `alex`: 1 to 64 letters, digits, `.`, `_`, `-` or `@`) with a kind, `agent` or `person`, and the roles it belongs to. A principal the store does not hold may do nothing.
- A **role** holds rights. Two are built in: `server-admin` (everything) and `nobody` (nothing).

## Rights at model and cube level

| Right | On a model | On a cube |
|---|---|---|
| none | the model answers as one that does not exist: not listed, and named calls refused as for a missing model | the cube answers as one that does not exist |
| read | read every cube in it | read its cells |
| write | read, plus sandboxes, writes and commits of data | read and write its cells |
| admin | write, plus structure (rules, links, subsets, dimensions, cubes), revert and restore, export and delete the model | (model level only) |

- A cube right **overrides** the model right either way, but never above `write`: "read the model, write only the Forecast cube" is one model grant and one cube grant.
- Attribute cubes (`#_<Dimension>`) follow the model's right.
- `server-admin` may also create, import, rename, delete and restore models, read the server log, manage principals, roles and tokens, and see every session.
- Every tool has one access class, listed in [tools.md](tools.md): `read`, `write`, `admin`, `server`, or `anyone` for `guide`, which any connected session may call. `batch` checks each call inside it. A write is checked when it is made and again at commit.
- A refused call answers `AccessDenied`, naming the right it needs and the principal.
- **What a readable cube shows.** Rules and totals calculate over all data. `explain_cell` leaves out inputs in cubes the caller cannot read and counts them (`inputs_you_cannot_read`); `activity` leaves out their cells.

## Inside a model: dimensions, attributes, elements and cells

A model admin limits a role further inside a model, in a sandbox, with grants and rights rules that are part of the model ([model format](model-format.md): Grants, Rights rules):

- **A dimension itself:** `none` hides it and every cube that uses it; `maintain` lets a role with write on the model change its elements.
- **An attribute:** `none` hides it, its values and its alias names.
- **Elements and shared subsets:** `none`, `read` or `write`; a grant on a total covers what is under it. A role with no grant in a dimension is not limited by it; once it has one, an element no grant reaches is hidden.
- **Cells, by a rule:** a rights rule on a cube, or a slice of it, gives each cell `none`, `read` or `write` from the committed cells it reads, such as a status cube that locks a closed month. It only lowers a right. Only model admins and the rule's deciders write the cells it reads.

A cell's right is each role's lowest over the cell's elements and its rights rules, then the highest across the caller's roles. What a limited caller sees:

- Hidden models, cubes, dimensions, attributes, elements and subsets answer as unknown, the same as a misspelling, in every call; close matches and search list only what it can read. Totals keep their full value.
- A cell it may not read reads as `{"access": "none"}`; one it may read but not write has `"access": "read"` in `read_cells`, `read_only` in `read_slice`, and `read_only_because` in `explain_cell`.
- Writes, spreads, copies and loads refuse cells it may not write, naming the rights rule that decides it; `commit_sandbox` checks again.
- Rule text, subsets and link definitions that read something hidden from it are not shown, and explanations, Activity, diffs and the model list (`links_not_shown`) count what it cannot read without naming it.
- Its own `op_id`s and private subsets (`save_subset` with `"scope": "private"`, no sandbox) are its alone.

`save_grant` and `save_rights` change them; `check_rights` shows each role's right on a dimension's elements and the grant that decides each. The Explorer's Security tab shows a model's grants and rights rules, and a view as any role. Agents read the agent guide's *rights* topic (`guide` with topic `rights`). A caller no grant or rights rule limits works at full speed.

## Sandboxes

A sandbox belongs to the principal that opened it, and only its owner writes into it. A model admin may also read, check, commit or discard it: a swarm's manager reviews and commits its workers' sandboxes. A commit records who committed (`by`) and who opened the sandbox (`opened_by`). Commit checks again that the committer may write every cube the sandbox wrote, and holds admin if it changed structure.

## Tokens

- A token belongs to one principal and can only narrow what that principal may do: to some models (`--only-models`) and to a ceiling (`--read-only`, or `--ceiling write`). What a call may do is the principal's rights, cut to the token's models and ceiling. So a person can hand an agent a read-only token for one model without making a new role.
- A token is shown once, starts with `niisa_pat_` (so secret scanners find it in leaked files) and is stored only as a SHA-256 hash, with an 8-character id, its principal, models, ceiling, expiry and who made it. It expires after 90 days by default; an admin may make one that never does.
- Revoking a token takes effect on the next call. Removing a principal revokes its tokens. A revoked, expired or unknown token refuses every call of its session (`TokenInvalid`).
- A session acts for its token's principal, and its commits record the token's id. Neither the token nor anything that could rebuild it is ever logged.

## The author of every change

Every commit, revert, restore and structure change records its **principal**, in the commit log, so it survives restarts. Activity shows it and filters by it, and `explain_cell`'s history names it. Who a session acts for:

- **Over HTTP:** the principal of the token on every request, for MCP ([running.md, MCP over HTTP](running.md#mcp-over-http)) and the REST API alike ([rest-api.md](rest-api.md)); a REST call refused for a missing right answers 403.
- **On the local socket:** its token (`niisa connect --token`, `--token-file` or `NIISA_TOKEN`); else the name `niisa connect --principal NAME` gives; else the operating-system user at the other end of the socket.
- **Over stdio:** `niisa serve --principal NAME`, else the operating-system user that started the server. The Explorer acts for the same principal, as server admin.

## Managing it

From the command line, with or without a server running (each takes `--models FOLDER`; the default is `NIISA_MODELS`, else `~/.local/niisa/models`):

| Command | Does |
|---|---|
| `niisa access` | Show the store: principals, roles and grants |
| `niisa access on [--admin NAME]` | Turn access control on, with you (or NAME) as server admin |
| `niisa access off` | Turn it off: the store and its log are moved aside and kept |
| `niisa principal NAME [--role ROLE]... [--kind agent\|person] [--remove]` | Add, change or remove a principal |
| `niisa grant ROLE MODEL[/CUBE] RIGHT` | Give a role a right on a model or one of its cubes |
| `niisa revoke ROLE MODEL[/CUBE]` | Take that grant away |
| `niisa token create --principal NAME [--only-models A,B] [--read-only \| --ceiling write] [--expires 30d\|never] [--file PATH]` | Make a token, printed once or written to a file only you can read |
| `niisa token list` | The tokens, with their last use; never a token itself |
| `niisa token revoke ID` | Revoke a token |

Through MCP, for server admins only (no one else is offered them; with access control off, `list_access` and `create_principal` are offered so that an agent can see that and turn it on): `list_access`, `create_principal`, `create_token`, `revoke_token`, `grant` and `revoke`, each change logged as made by the admin who called it. An admin agent can set up its workers' principals and tokens itself; [swarms.md](swarms.md) shows how.
