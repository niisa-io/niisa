# Running the server

`niisa serve` runs a server in the foreground, for an agent talking to it over stdio or for a service manager. To run one in the background and manage it from the command line:

| Command | What it does |
|---|---|
| `niisa start DIR [serve options]` | Starts the server for DIR (a models folder, or one model's engine directory) in the background on the socket `DIR/niisa.sock`, and returns once it answers: how long it took, the models it serves, any it could not open, and the Explorer's link when `--ui` is given. Its output is appended to `DIR/logs/server.out`; `DIR/niisa.pid` records how it was started. If it stops while starting, the last lines it printed say why. |
| `niisa stop DIR` | Stops it cleanly with SIGTERM: the call in flight finishes and is answered, then it exits. Committed work is always safe; open sandboxes come back at the next start, refreshed onto the model if its structure changed since they opened ([sandboxes](sandboxes.md#stops-and-restarts)). |
| `niisa restart DIR [serve options \| --normal]` | Stops and starts it again: with the options given, else those it was started with. A newly installed build takes over. `--normal` starts it as before without `--safe`, `--only` and `--skip`. |
| `niisa status DIR` | Whether it runs (exit status 0, or 3 if not), its process, uptime and arguments, whether a newer build is installed than the one running, and its models (with any unavailable, and safe mode). |

For the same in a browser page that is there even when the server is not, with its logs and start-up options, use [Niisa Control](control.md).

The commands find a server by its command line, so they also work for one started some other way (the Claude Desktop launcher, a shell, a service manager). A Unix socket's path must be short (under 104 characters); pass `--socket PATH` for a folder with a long path.

## When something is wrong

- **Models open one at a time, the smallest first**, on a server started over a models folder (`niisa start`): it answers at once, and each model is served as soon as it is open. A model whose links read another waits for that one, so a start shows no old numbers. A call to a model still opening waits up to 10 seconds, then answers `ModelOpening`. The Explorer shows each model's state: green open, amber opening or needing attention, red down.
- **A disk that is nearly full**: below 100 MB free (`NIISA_MIN_FREE_MB`) on a model's disk, commits to it are refused with `DiskFull` and change nothing; reads and open sandboxes go on, and commits work again once there is space. If a commit still cannot be saved, only its own model is opened again, as its last commit left it.
- **A model that cannot be opened** does not stop the server: it is set aside, listed as unavailable with its problem (in `start`'s answer, `status`, `describe_model` and the Explorer), and the other models are served. Links that read it keep the values they last had, and answers from a model with such a link say so (`model_warnings`); commits that change the structure of a model it may link to wait until it is open. Once it is mended, **Try again** on the Explorer's server page opens it without a restart. See [logging](logging.md#when-a-model-cannot-be-opened-and-safe-mode).
- **Safe mode** (`niisa start DIR --safe`, or `niisa restart DIR --safe`) opens every model read only, writes nothing to the model folders, does not fill links between models, and logs every call. Use it to look at models after a crash or a bad change without risking more; `niisa restart DIR --normal` (or the Explorer's "Restart normally") goes back.
- **`--only MODEL` / `--skip MODEL`** open just some models, for example to start everything except one that keeps failing.
- **A damaged data file is refused, never served.** Every file niisa writes in a model's engine directory carries a checksum, and the commit log one per record. They are checked each time the model opens, so a byte changed by a failing disk or a bad copy stops that model from opening, with the file named, instead of giving a wrong number. Restore the model's folder from a backup. Files written before niisa had checksums still open; each gets one when it is next rewritten.
- **A missing data file is refused too.** `files.json` in the engine directory lists the model's data files. A model with one of them missing, or its commit log, does not open, and the file is named. A directory without a list (from an earlier version) gets one, of the files there, when a server next opens it. If only `files.json` itself is lost, `niisa repair` makes it again; do that only when the rest of the folder is whole.
- **`niisa check DIR`** says what is wrong, changing nothing (not even a lock file). DIR is a models folder (every model, and the links between them), a model's folder or its engine directory. It reads each model's files and commit log, opens the model in memory as a server would (replaying every commit), fills the links, and lists:
  - **errors**: the model cannot be served (a damaged file, a commit log that cannot be read, a model that fails to open, a link that cannot be filled);
  - **warnings**: it can, but something needs attention (a commit log ending in a record cut short, names the naming rules refuse for new names);
  - **notes**: a running server holds the model; a commit log large enough to slow every start (a checkpoint folds it in).

  Each says what to do. Exit status 0 without errors, 1 with. It needs memory and time like a start: about 30 s and 2 GB for the sample models with 1.2M attribute values.

  **`niisa check DIR --files`** checks only that the files are all there, their checksums and the commit log, without opening the model, so it needs little memory and only the time it takes to read the files. DIR can be a backup: run it on a copy of the models folder before relying on it. `files` in its answer counts the files checked, those without a checksum, those damaged and those missing.
- **`niisa repair DIR [--to-version N] [--apply]`** makes a model open again, losing as little as possible. It is for people (no tool does it) and needs the server stopped (`niisa stop`). Without `--apply` it only says what it would do. With it, it first copies the model's folder to `.repairs/<model>-<time>/` in the models folder, then cuts a commit log that ends in a record cut short back to its last whole record (a last record written in full and damaged since stops a start, as it may hold an acknowledged commit; repair says so, and takes it out too), and when the model does not open (a commit that fails on replay) opens it at the latest version that does, trying versions on a scratch copy; the commits it takes out are kept in `set_aside_commits.log` beside the copy, to replay once what broke them is fixed. `--to-version N` opens it at version N instead (to undo a run of bad commits; reverting through a sandbox is the usual way while the model opens). Versions a checkpoint folded into the data files cannot be taken out, and a damaged data, model or state file is not guessed at: restore those from a backup. `niisa check` afterwards confirms.

## MCP over HTTP

`niisa serve FOLDER --models --http 127.0.0.1:8770` (or `niisa start FOLDER --http 127.0.0.1:8770`) also answers MCP's Streamable HTTP transport at `http://127.0.0.1:8770/mcp`, for agents on other machines, in containers, or in clients that take a URL instead of a command. Each request runs through the same call threads as socket sessions.

- **Tokens on every request.** A client sends `Authorization: Bearer niisa_pat_...`; without a valid token the answer is a bare 401. Make one with `niisa token create --principal NAME` ([access.md](access.md)); the session acts for that principal, within the token's models and ceiling. The server will not start on a folder without an access store holding a server admin (`niisa init` makes one, with a first token in `access/admin.token`).
- **Sessions.** `initialize` answers with an `Mcp-Session-Id` header; send it on every later request. A session is used only with the token that started it, ends with `DELETE /mcp`, and is dropped after an hour unused. `GET /mcp` answers 405: niisa sends nothing unasked.
- **TLS.** On 127.0.0.1 plain HTTP is allowed (an agent on the same machine, or a reverse proxy in front). On any other address niisa refuses to start without `--tls-cert FILE --tls-key FILE` (PEM; rustls).
- **REST.** The same server answers each tool at `POST /v1/tools/{tool}`, with an OpenAPI description at `GET /v1/openapi.json`, under the same tokens, rights and rate ([rest-api.md](rest-api.md)).
- **Limits.** `--http-rate N` requests a minute per token (default 3000); a request over that answers 429 with `Retry-After`. Bodies up to 64 MB; one JSON-RPC message per request.
- **Browsers.** A request with an `Origin` header is refused (403) unless `--http-allow-origin ORIGIN` names it; this stops a web page (or a DNS-rebinding trick) from calling a local server.
- **Logging.** Each request is logged with its principal and token id (refusals at info, others at debug); the token and the `Authorization` header never are.

A client configuration, for clients that take a URL and headers:

```json
{"type": "http", "url": "http://127.0.0.1:8770/mcp", "headers": {"Authorization": "Bearer niisa_pat_..."}}
```

## On a Linux server

Let systemd run the server itself: [`deploy/niisa.service`](../deploy/niisa.service) is a sample unit (`niisa serve`, restarted on failure, stopped with SIGTERM, output in the journal). Agents connect with `niisa connect /srv/niisa/models/niisa.sock`; people open the Explorer on the port given to `--ui`. `niisa status /srv/niisa/models` works there too.

## Licence and source link

`niisa --version`, the MCP handshake (`serverInfo`: `license`, `source`, `commit`), and Niisa Control's header all show the version, the commit the binary was built from and a link to the matching source; `--version` and the handshake also give the licence (AGPL-3.0-only), and in Control's header it is the link's hover text. The Explorer's toolbar shows none of these. The commit is recorded when the binary is built: from `git`, or from `NIISA_COMMIT` when there is no `.git` (the Docker build passes it as a build argument).

The link goes to the public repository at that commit. If you run a modified niisa for others over a network, the AGPL asks you to offer them your modified source: set `NIISA_SOURCE_URL` to your source's address, when building or when starting the server, and every one of these links points there instead.
