# Limits

What niisa does not do, and where it slows down, as measured. The numbers come from one Linux server with 12 cores and 23 GB of memory, on a realistic model of 87 million cells (with rules and links to another model), on one cube of a billion cells, and on a cube of 10 million cells with a dimension of a million elements. [Performance](../engine/src/guide/performance.md) has the fast paths; this page is the other side.

## Size and memory

- **Models live in memory.** A stored cell takes about 16 bytes (a billion cells in under 16 GB), plus the text of names and attributes. The machine's memory bounds model size; one billion cells were loaded and checked, cell by cell, on the 23 GB server.
- **One machine.** One server serves a models folder, and a second process cannot open models another holds (`niisa connect --start` shares the one). There is no cluster and no replica.
- **A rule that makes very many new cells in a sandbox copies its cube.** At a billion cells, a rule giving 100 million new cells in a sandbox ran the 23 GB server out of memory; at 230 million cells it took 18 s and 4.4 GB more.
- **Sandbox size:** 10 million changed cells, rule results included. Commit and go on in a new sandbox.
- **Very many text attributes in one load need memory.** Loading a new dimension of 1 million elements with 8 text attributes each took 135 to 144 s and peaked at 23 GB, all the server had; a smaller machine may run out. With 100,000 elements it took 7 s and 2.6 GB.

## Time

| What | At what size | Time |
|---|---|---|
| Restart, until it serves again | 1 billion cells, one cube | 124 s |
| Restart, until it serves again | 87 million cells, with links to another model | about 250 s |
| Add an element | 87 million cells | 4 to 10 s |
| Add a child under a leaf (the leaf becomes a total) | 87 million cells | 21 to 32 s |
| Delete an element that holds data | 87 million cells | 336 to 358 s |
| Add, move or delete one element in a sandbox | a dimension of 1 million elements, 10 million cells | 3.8 to 4.9 s, then 1.2 to 3.8 s to commit |
| Write one cell | a dimension of 1 million elements, 10 million cells | 0.03 s |
| Load 10 million cells just after loading 1 million elements | a dimension of 1 million elements | 8.7 s |
| Restart, until it serves again | a dimension of 1 million elements, 10 million cells | 33 s |
| Move 1 million elements with `load_dimension` | 1 million elements | 78 to 89 s |

A call to a model that is still opening waits up to 10 s, then is told so; the other models answer meanwhile. Settle a model's structure before agents work in it, and batch structure changes into one sandbox.

## What survives

- **An open sandbox that brought back cells a remove set aside is lost on a restart.** Any other comes back, on the version of the model it stands on, its structure changes too (each makes the start longer by about the time its own model took to build); if the model's structure changed since it opened, it comes back refreshed onto the model as it is now, as `refresh_sandbox` would: its values win, a cell or definition others changed since is flagged so its commit needs `keep_mine`, and writes to objects deleted since are dropped; values it reads through links from other models come back as those models hold them now ([sandboxes.md, Stops and restarts](sandboxes.md#stops-and-restarts)). Committed work survives any stop of the server process, including a crash, and a power cut on a disk that keeps what it was told to sync. Commit what you want to keep ([sandboxes](sandboxes.md)).
- **A damaged file stops its model; niisa does not mend it.** A changed byte in a data file is found by its checksum when the model opens, and the model is refused rather than served with a wrong number; so is a model with a data file missing. niisa keeps one copy of each file, so keep backups of the models folder, and check them with `niisa check BACKUP --files` ([running](running.md#when-something-is-wrong)). A file damaged while the server runs is found at the next start, or when niisa next rewrites it.
- **History reaches back 90 days.** Undo or restore past that is refused, naming the oldest version left; current values are never affected.
- **Every call has a work budget** (300 s by default). A call over it is stopped and changes nothing.

## Access and security

- **Rights reach models, cubes, dimensions, attributes, elements and cells.** Principals, roles and tokens decide who may read or write each model and cube; inside a model, grants and rights rules limit dimensions, attributes, elements and cells ([who may do what](access.md), [rights for agents](../engine/src/guide/rights.md)). They protect what agents see and change through niisa.
- **Bearer tokens only.** MCP over HTTP and the REST API need a token on every request (tokens expire after 90 days unless set otherwise) and TLS on any address but 127.0.0.1 ([running](running.md#mcp-over-http)). There is no sign-in (OAuth).
- **Shell access bypasses roles.** Anyone who can read or write the models folder can read or change the models directly. Give such an agent its own machine or container ([SECURITY.md](../SECURITY.md)).
- **No encryption at rest.**

## Platforms

- macOS (Apple silicon and Intel) and Linux (x86-64 and Arm) run niisa natively.
- Windows runs it in Docker (the container image).
- The macOS binary is not signed: macOS refuses one downloaded in a browser. Install with the install script, `uvx` or Homebrew, which macOS accepts.

## People's tools

- **Niisa Explorer has no typing into cells.** Values change through an agent, or a CSV file imported in the Explorer ([Explorer](ui.md)).
- **No templates for time, versions or measures.** Dimensions are built element by element, or loaded from a file with `load_dimension`; give months their dates as `date` attributes.
