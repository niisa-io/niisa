# Who may do what: principals, rights and tokens

A models folder with an **access store** checks every call against the caller's rights. `niisa init` makes one, with you as server admin and a first token. A folder without a store checks nothing: whoever starts the server has every right, and so does every agent connected to it. [SECURITY.md](../SECURITY.md) has the trust model: what this protects against, and what it does not.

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

## Sandboxes

A sandbox belongs to the principal that opened it, and only its owner writes into it. A model admin may also read, check, commit or discard it: a swarm's manager reviews and commits its workers' sandboxes. A commit records who committed (`by`) and who opened the sandbox (`opened_by`). Commit checks again that the committer may write every cube the sandbox wrote, and holds admin if it changed structure.

## Tokens

- A token belongs to one principal and can only narrow what that principal may do: to some models (`--only-models`) and to a ceiling (`--read-only`, or `--ceiling write`). What a call may do is the principal's rights, cut to the token's models and ceiling. So a person can hand an agent a read-only token for one model without making a new role.
- A token is shown once, starts with `niisa_pat_` (so secret scanners find it in leaked files) and is stored only as a SHA-256 hash, with an 8-character id, its principal, models, ceiling, expiry and who made it. It expires after 90 days by default; an admin may make one that never does.
- Revoking a token takes effect on the next call. Removing a principal revokes its tokens. A revoked, expired or unknown token refuses every call of its session (`TokenInvalid`).
- A session acts for its token's principal, and its commits record the token's id. Neither the token nor anything that could rebuild it is ever logged.

## The author of every change

Every commit, revert, restore and structure change records its **principal**, in the commit log, so it survives restarts. Activity shows it and filters by it, and `explain_cell`'s history names it. Who a session acts for:

- **Over HTTP:** the principal of the token on every request ([running.md, MCP over HTTP](running.md#mcp-over-http)).
- **On the local socket:** its token (`niisa connect --token`, `--token-file` or `NIISA_TOKEN`); else the name `niisa connect --principal NAME` gives; else the operating-system user at the other end of the socket.
- **Over stdio:** `niisa serve --principal NAME`, else the operating-system user that started the server. The Explorer acts for the same principal, as server admin.

## Managing it

From the command line, with or without a server running (each takes `--models FOLDER`; the default is `NIISA_MODELS`, else `~/.local/niisa/models`):

| Command | Does |
|---|---|
| `niisa access` | Show the store: principals, roles and grants |
| `niisa principal NAME [--role ROLE]... [--kind agent\|person] [--remove]` | Add, change or remove a principal |
| `niisa grant ROLE MODEL[/CUBE] RIGHT` | Give a role a right on a model or one of its cubes |
| `niisa revoke ROLE MODEL[/CUBE]` | Take that grant away |
| `niisa token create --principal NAME [--only-models A,B] [--read-only \| --ceiling write] [--expires 30d\|never] [--file PATH]` | Make a token, printed once or written to a file only you can read |
| `niisa token list` | The tokens, with their last use; never a token itself |
| `niisa token revoke ID` | Revoke a token |

Through MCP, for server admins only (no one else is offered them): `list_access`, `create_principal`, `create_token`, `revoke_token`, `grant` and `revoke`, each change logged as made by the admin who called it. An admin agent can set up its workers' principals and tokens itself; [swarms.md](swarms.md) shows how.
