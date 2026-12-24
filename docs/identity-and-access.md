# Milestone 10: identity and access (design for Release 1)

**Status: approved by the user, Dec 9, 2026** (all eight questions answered as recommended; see Decisions at the end). Building starts after the restructure work in Order 0, as the first part of Release 1.

## What it is for

Niisa 0.1 serves agents that are not on the server's machine: cloud agents, the OpenAI Agents SDK, n8n, claude.ai, the public demo server. Each needs its own identity, rights the server enforces, and its name on every commit. Over stdio today, anyone who can start the process has every right, and a commit records only its sandbox.

Release 1 covers the **model and cube level**. Dimension and element rights, and cell-level security, come after it (open, decided Dec 3). Those levels are drafted in [security-model.md](security-model.md), which also gives every level in one table.

## What is already decided

- **Per-agent principals,** never a shared account (design doc, Nov 13).
- **Bearer tokens over HTTP,** created and revoked per principal, stored hashed, with an optional expiry, never logged. No basic auth. One authenticator interface, so another way to sign in can be added without changing the engine (Nov 13).
- **Over stdio there is no login:** the operating-system user who starts the process is trusted, and `--principal` names who the audit records (Nov 13).
- **Rights none, read, write and admin,** given to roles; principals belong to roles (Nov 13).
- **No leaks through side doors:** describe_model lists only what the caller can see; errors and search never reveal hidden names; explain_cell and drill_through leave out what the caller cannot read and say so; rules calculate over all data (Nov 13).
- **A sandbox belongs to its creator** (Nov 13).
- **Identity, tokens, roles and object security are open,** never paid (Nov 13, Dec 3).
- **The HTTP server listens on 127.0.0.1 unless told another address, and never without a token.** TLS is open (Dec 9).
- **Permissions are the engine's, never the prompt's;** one scoped token per agent (Dec 9, trust model).

## The design

### Principals, roles and tokens

- A **principal** is a name (`forecast-agent`, `alex`) with a kind (agent or person, shown in Activity) and the roles it belongs to.
- A **role** holds rights. Two built-in roles: `server-admin` (everything, including managing principals and models) and `nobody` (no rights; the default for a new principal).
- A **token** belongs to one principal. It can only narrow what the principal may do: a list of models (default: all the principal can reach) and a ceiling (`read` or `write`; default: none, so the principal's own rights, which lets an admin's token manage the server; `--read-only` or `--ceiling write` narrow it). So a person can hand an agent a read-only token for one model without creating a new role. What a call may do = the principal's rights, cut to the token's models and ceiling.
- Tokens are 256 random bits shown once, with a recognisable prefix (`niisa_pat_`) so secret scanners find them in leaked files. The server stores a SHA-256 hash, a short id, the expiry, the time of last use and who created it. Revoking one takes effect on the next call.
- Expiry: **90 days by default**, `never` allowed by an admin (decision 2).

### Rights at model and cube level

| Right | On a model | On a cube |
|---|---|---|
| none | the model is invisible: not listed, and named calls answer as for a model that does not exist | the cube is invisible, as for the model |
| read | read every cube in it (unless a cube says less) | read its cells |
| write | read, plus sandboxes, writes and commits of data | read and write its cells |
| admin | write, plus structure: rules, links, subsets, dimensions, cubes, `restructure_cube`, revert and restore, export and delete the model | (admin is model level only) |

- A cube right **overrides** the model right in either direction, but never above the model's `write`: "read the model, write only the Forecast cube" is one model right and one cube right.
- Server rights (`server-admin`): create, import, rename, delete and restore models; `server_log`; manage principals, roles and tokens; see every session.
- Each tool is given one access class in `tools.json`: read, write, admin or server. A test fails if a tool has none, as `features.toml` will do for tiers. `batch` checks each call inside it.
- A write checks the right when it is made and again at commit, because rights may change between them (Nov 13).
- **What a readable cube reveals:** a total is the sum over all its inputs, and a rule may read a cube the caller cannot see; the result is shown, the hidden inputs are not (explain_cell names them only as "inputs you cannot read: N"). Documented in the trust model. Links follow the same rule.

### Sandboxes

A sandbox belongs to the principal that created it. Only its owner writes into it. A model admin may also read, diff, explain, validate, refresh, copy, commit or discard it: a swarm's manager reviews and commits its workers' sandboxes (decided Dec 14). A commit by someone other than the opener records both: `by` is who committed, `opened_by` who opened the sandbox. Other principals see neither the sandbox nor its name. Sharing a sandbox for writing comes with the swarm features (S5), where proposals need it.

### The commit author, and the audit

- Every commit, revert, restore, structure change and access change records the **principal** and the **token id** beside the sandbox, op_id and time it records today. Activity, explain_cell's history and diff answers show the author.
- Over stdio and the Unix socket: `--principal NAME` on `niisa serve` and `niisa connect`; the default is the operating-system user. Local connections stay trusted (the trust model says why: they can read the files anyway).
- Tamper evidence (each commit record carrying a hash of the one before, `niisa audit verify`), agreed for milestone 10 on Nov 16, comes after 0.1 (decision 4).

### Where principals, roles and grants live

**Recommended:** one access store for the server, in the models folder (`access/`), outside any model: principals, roles, token hashes, and the grants (role, model, cube, right). Every change to it is appended to an access log (who, when, what, before and after), kept like the commit log, so the audit stays complete. Changed only by server admins, through MCP tools and the command line.

The Nov 13 design held rights as cells in system cubes inside each model, changed in sandboxes and revertible with the model. That suits element rights over subsets (after Release 1), but at model level a model cannot hold the rights that decide who sees it, and principals span models. The user chose the access store (decision 1).

### Managing it: tools and the command line

- **MCP tools** (server-admin only; not offered to anyone else, so they cost other agents no tokens): `list_access`, `create_principal`, `create_token`, `revoke_token`, `grant`, `revoke`. Agent-first: an admin agent sets up its workers' tokens itself.
- **Command line,** for the first token and for when no server runs: `niisa token create --principal NAME [--only-models A,B] [--read-only] [--expires 30d]`, `niisa token list`, `niisa token revoke ID`, `niisa grant ROLE MODEL[/CUBE] RIGHT`. They change the store file directly (a running server reads it again on its next call), so they work with or without a server.
- **Bootstrap:** `niisa init` creates a `server-admin` principal for the operating-system user and writes its first token to a file only that user can read (as `--ui-url-file` does today). The HTTP server refuses to start until an access store with at least one admin exists.

### The HTTP transport

- MCP's **Streamable HTTP**: one endpoint, `POST /mcp`, JSON-RPC in, a JSON answer out (the spec allows a plain JSON answer instead of an event stream; Niisa has no server-sent messages yet). `GET /mcp` answers 405. Sessions by the `Mcp-Session-Id` header, each one a session on the server page, as socket sessions are.
- It runs on the hub and call threads the Unix socket server already uses: reads side by side, writes one at a time. Nothing in the engine changes for it.
- **Every request** carries `Authorization: Bearer <token>`; without a valid one the answer is 401 with no detail. The `Origin` header is checked (the MCP spec requires this against DNS rebinding, which matters most on 127.0.0.1).
- **Address and TLS** (decision 3): `--http ADDR:PORT`, default `127.0.0.1:8770`. On 127.0.0.1, plain HTTP is allowed (for a reverse proxy in front, or an agent on the same machine). On any other address Niisa refuses to start without TLS: `--tls-cert` and `--tls-key` files (rustls), or a reverse proxy on the machine.
- **Limits** (open, for every user): a call rate per token (in `niisa.toml`; the demo server sets it low), a request size cap, and the work budget that exists today.
- Logging: the principal and token id are logged with each call; a token never is, nor an `Authorization` header.
- **OAuth sign-in is not in 0.1** (decision 6). Checked Dec 9: claude.ai custom connectors take a fixed `Authorization` header; the OpenAI Agents SDK, LangGraph's MCP adapters and n8n's MCP client tool take headers too. The integration recipes confirm each before release. OAuth (MCP's authorization spec) comes when a client needs it, behind the same authenticator interface.

### The Explorer and Niisa Control

They stay on 127.0.0.1 with their per-run link token, which is server-admin. On a remote server a person reaches them through an SSH tunnel. People signing in to the Explorer with their own principal, and seeing only what it may, comes after 0.1 (decision 7).

### Both engines

Rights decide what an answer contains (describe_model's lists, refusals, explain_cell's left-out inputs), so the Python reference implements principals, grants and checks, and the differential tests compare refusals and filtered answers. The HTTP transport, TLS and rate limits are the Rust server's alone; their tests drive it over HTTP.

## Build order

Each step a pull request, with its slow suite on the test server.

1. **The author.** `--principal`, the principal on every commit and change record, shown in Activity, history and the server page. No rights yet; everything still allowed. Changes the commit record, so it waits for the restructure work to merge. **Built** (Dec 14): `niisa serve --principal NAME` names who the stdio session and the Explorer act for (default: the operating-system user that started the server); a socket session acts for the operating-system user at the other end of the socket (its peer credentials), or for the name `niisa connect --principal NAME` puts in initialize's `_meta` (`niisa/principal`). Names are 1 to 64 letters, digits, `.`, `_`, `-` or `@`. Each commit's record (`about.by.principal`, in the commit log, so it survives restarts and checkpoints) carries it: writes, loads, sandbox commits, structure changes, reverts and restores. Activity shows it and its `by` filter matches it; the Explorer's engine view lists each session's principal. explain_cell's history gets the author with step 2, in both engines (the differential tests compare its answers key by key). Tests: `tests/test_author.py`.
2. **Rights.** The access store and log, roles, grants at model and cube level, access classes in `tools.json`, checks in every tool and in `batch`, filtered answers, sandbox ownership; both engines. **Built in the Rust server** (Dec 14): the store is `access/access.json` in the models folder, each change appended to `access/log.jsonl` (who, when, what, before and after); `niisa access`, `niisa principal NAME --role ROLE`, `niisa grant ROLE MODEL[/CUBE] RIGHT` and `niisa revoke` change it, and a running server reads it again on its next call. No store: nothing is checked, as before. With one, every session is checked, local ones too; a principal the store does not hold has no rights; a store that cannot be read refuses every call (`AccessStoreBroken`) until fixed. Each tool's class is in `tools.json` (`access`) and shown in [tools.md](tools.md). A model or cube the caller cannot read answers as one that does not exist, and is left out of describe_model and the model list; a refused call answers `AccessDenied`, naming the right it needs and the principal. A sandbox is used only by the principal that opened it (a model admin may discard it); commit checks again that the principal may write every cube the sandbox wrote, and holds admin when it changes structure. explain_cell leaves out inputs in cubes the caller cannot read and counts them (`inputs_you_cannot_read`); activity leaves out their cells. `batch` checks each call. The Explorer is server admin. Attribute cubes (`#_<Dimension>`) follow the model's right. The Python reference has the same checks (`niisa_ref/access.py`), and `tests/test_rights_parity.py` compares both engines' answers with five principals sharing one server. explain_cell's history now names each commit's principal (`by`), in both engines. Tests: `tests/test_rights.py`, `tests/test_rights_parity.py`.
3. **Tokens and their tools.** Hashing, expiry, revocation, the admin MCP tools, the command line, bootstrap in `niisa init`. **Built** (Dec 14), both engines: `niisa token create --principal NAME [--only-models A,B] [--read-only | --ceiling write] [--expires 30d|never] [--file PATH]` prints the token once (or writes it to a file only you can read); the store keeps its SHA-256 hash, an 8-character id, the principal, models, ceiling, expiry (90 days by default) and who made it. `niisa token list` shows them with their last use (`access/last_used.json`), never the token; `niisa token revoke ID` revokes one, and removing a principal revokes its tokens. A session gives its token at initialize (`niisa connect --token TOKEN`, `--token-file PATH` or `NIISA_TOKEN`; `_meta` `niisa/token`): it then acts for the token's principal, cut to its models and ceiling, and its commits record the token's id. A token that is revoked, expired or not this server's refuses every call of the session (`TokenInvalid`). Server admins get the MCP tools `list_access`, `create_principal`, `create_token`, `revoke_token`, `grant` and `revoke`, listed only for them on a server with a store; each change is logged as made by them. `niisa init` makes the operating-system user `server-admin` and writes a first token to `access/admin.token` (0600); a folder with a store keeps it. Neither the token nor anything that could rebuild it is logged. Tests: `tests/test_tokens.py`, which also compares both engines' answers.
4. **The HTTP transport.** Streamable HTTP on the hub, bearer check, Origin check, 127.0.0.1 default, refusal without tokens and without TLS off loopback, rate limits, logging. **Built** (Dec 14), `engine/src/http.rs`: `--http ADDR:PORT` (or a port, on 127.0.0.1) answers `POST /mcp` and `DELETE /mcp` on the socket server's call threads. The bearer token is checked on every request (a bare 401, logged with the reason); `initialize` opens a session acting for the token's principal (initialize's `_meta` cannot rename it) and answers with `Mcp-Session-Id`, which works only with the same token; sessions close after an hour unused. A request with an `Origin` not allowed by `--http-allow-origin` is refused. `--http-rate` (default 3000 a minute per token) answers 429 beyond it. TLS from `--tls-cert` and `--tls-key` (rustls with ring); without them niisa refuses any address off 127.0.0.1, and it refuses to start on a folder without an access store holding a server admin. Bodies up to 64 MB, one JSON-RPC message per request, at most 256 connections and 1,000 sessions. Each request is logged with its principal and token id, never the token. Tests: `tests/test_http.py`. [running.md](running.md#mcp-over-http) has the client configuration.
5. **The security review** of the network path (gate item 4), with the trust model as written; then the integration recipes over HTTP. **Review done** (Dec 14): [security-review-network.md](security-review-network.md), threat by threat with tests; it found and fixed three problems (the body read before the token, duplicate framing headers, no deadline for a request's head). [SECURITY.md](../SECURITY.md)'s trust model now describes what is built. Still to do: the integration recipes over HTTP (the official MCP TypeScript SDK already connects).

Steps 1 to 3 are useful before HTTP: local agents get identities, and the multi-agent trial can run with one token each.

## Decisions (the user, Dec 9)

1. **Where rights live:** one access store for the server, in the models folder, outside any model, with an append-only access log. (Element rights over subsets, after Release 1, may still use system cubes.)
2. **Token expiry:** 90 days by default; an admin may create one with `never`.
3. **TLS:** built in, from certificate and key files (rustls). Plain HTTP only on 127.0.0.1; any other address without TLS is refused at start.
4. **Tamper evidence** (hash chain, `niisa audit verify`): after 0.1. Every commit still records its author in 0.1.
5. **Sandboxes:** only the owner writes; model admins may also read, check, commit and discard them (Dec 14, for swarm managers). Sharing for writing comes with S5.
6. **OAuth:** not in 0.1; bearer tokens only, OAuth later behind the same authenticator interface.
7. **Explorer sign-in:** after 0.1; the Explorer stays on 127.0.0.1 with its admin link, reached through an SSH tunnel on a remote server.
8. **Rules over hidden cubes:** calculate over all data (Nov 13 confirmed); explain_cell hides the inputs the caller cannot read, and the trust model says so.
