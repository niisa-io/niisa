# Server log

`niisa serve` writes what happens as JSON lines, one event per line, so a person or a tool can see what the server did and why it stopped. Logging is on by default. The commands that change an engine directory (`niisa load`, `niisa checkpoint`, `niisa compile`) write to the same log, each as its own run.

## Where and how much

| Option | Default | Effect |
|---|---|---|
| `--log-dir DIR` | `<engine dir>/logs` | Where `niisa.log` is written |
| `--log-level LEVEL` or `NIISA_LOG_LEVEL` | `info` | `debug`, `info`, `warn`, `error`, or `off` for no log; the flag wins over the variable |
| `NIISA_LOG_MAX_BYTES` | 10 MB | Size at which `niisa.log` rotates to `niisa.log.1` (the last five files are kept) |
| `NIISA_LOG_MEMORY_SECONDS` | 300 | How often a `memory` event is written (0: never) |
| `NIISA_LOG_SLOW_MS` | 1000 | Calls at least this slow are logged as `slow_call` |
| `NIISA_CALL_BUDGET_S` | 300 | The work budget: a call that starts new work (a write, a structure call) is stopped past this many seconds and changes nothing (`BudgetError`). Commits, refreshes, loads and link fills are not stopped. 0 turns it off |
| `NIISA_SANDBOX_MAX_CELLS` | 10000000 | The sandbox cell limit: a write in a sandbox (in a call the work budget covers) that would make the sandbox hold more changed cells than this, the cells rules recalculate included, is stopped and changes nothing (`BudgetError`). A sandbox a refresh took past the limit may still change the cells it holds. Writes to the model itself, commits and refreshes are not limited. 0 turns it off |

Writing the log never stops or slows the server: if a write fails, the server says so once on stderr and carries on.

## Debugging

`--log-level debug` (or `NIISA_LOG_LEVEL=debug` in the environment, which needs no change to how an MCP client launches the server) adds a `call` event for every tool call, with its arguments, and the sandbox events below. Use it when testing or following an agent's session; it is too verbose for normal running.

## Every event

| Field | Meaning |
|---|---|
| `v` | Event schema version (1) |
| `ts` | UTC time, ISO 8601 with milliseconds |
| `level` | `debug`, `info`, `warn` or `error` |
| `kind` | What happened (below) |
| `run` | This server run's id; every event of one run shares it, and commit records carry it |
| `pid` | Process id |

## Kinds

| Kind | Level | Fields |
|---|---|---|
| `previous_run_ended_uncleanly` | warn | `previous_run`, `last_event`, `last_event_ts`: the run before this one logged no `shutdown` (killed, crashed or lost power). Written first, before `startup` |
| `startup` | info | `command` (`serve`, `load`, `checkpoint`, `compile`), `dir`, `niisa_version`, `log_schema`, and the command's options (`durable` and `threads` for serve; `cube`, `file`, `replace`, `strict` for load; `model_dir`, `discard_commits` for compile) |
| `recovery` | info | `version`, `commits_replayed`, `cells_replayed`, `log_bytes`, `read_log_seconds`, `start_to_serving_seconds` (durable servers) |
| `serving` | info | `model`, `version`, `build_seconds`, `max_rss_mb`: the model is open |
| `start_phases` | info | `dir`, `seconds`, `cores`, `phases`, `rules`, `slowest_rules`: where opening the model spent its time. Each phase has its `seconds`, the `cores` it kept busy on average and the memory held after it (`rss_mb`); `slowest_rules` names up to 15 rules with their `cube`, `cells`, `seconds` and `cores` |
| `model_unavailable` | error | `model`, `dir`, `problem`, `seconds`: a model of the folder could not be opened (or opening it panicked); it is set aside and the others are served |
| `model_opened` | info | `model`, `seconds`: opened beside the models already served |
| `model_reopening` | error | `model`, `problem`, `sandboxes_lost`: as `model_reopened`, for a large model, opened again while the others are served |
| `not_saved` | error | `problem`: a commit could not be written to disk (full, or failing); it was not made, and its model is opened again |
| `numbers_not_reserved` | warn | `problem`: sandbox numbers could not be saved ahead; opening a sandbox tries again |
| `model_left_out` | info | `model`, `dir`, `why`: not opened, as `--only` or `--skip` asked |
| `links_filled` | info | `links` (or `models`, those just opened), `seconds`: the links between models were filled at start |
| `links_not_filled` | error, or info in safe mode | `links`, `problem`, `seconds`; or `why: "safe mode"`. The models are served all the same |
| `ready` | info (warn when a model is unavailable) | `models` (served), `unavailable` (each `name`, `folder`, `problem`, `left_out`, `state`), `safe`, `startup_seconds`: from the start of the process until every model is open or down (a shared server answers calls for each model as it opens). Also printed to stderr as `{"ready": ...}` |
| `commit` | info | `version`, `sandbox` (null for a direct write, with `direct_write` and `cube`), `cells_changed`, `structure_changes`, `ms` |
| `refused` | info | `tool`, `error` (the error kind), `problem`, `sandbox`: a call answered with an error |
| `call` | debug | `tool`, `ms`, `error`, `arguments` (cut to 2,000 characters), `response_chars`: every tool call |
| `sandbox_created` | debug | `sandbox`, `name`, `from_sandbox`, `revert_version`, `base_version` |
| `sandbox_refreshed` | debug | `sandbox`, `base_version`, `conflicts` (how many) |
| `sandbox_discarded` | debug | `sandbox`, `writes_dropped` |
| `slow_call` | warn | `tool`, `ms`, `request_chars`, `response_chars`, `error`, `sandbox` |
| `slow_hold` | warn | A call of an agent or the Explorer that waited for the server and worked for 1 s or more in all: `who` (the agent's client name, `agent` if it gave none, or `explorer`), `session`, `tool`, `model`, `wait_ms`, `work_ms`, and `waited_behind` (up to 3 calls running when it asked, each with `who`, `session`, `tool`, `model`). `slow_call` counts work only; this tells a call that waited from one that worked |
| `internal_error` | error | `tool`, `problem`, `arguments` (cut to 2,000 characters): a bug; the call failed and the server kept serving |
| `model_reopened` | error | `model`, `problem`, `sandboxes_lost`, `version`, `seconds`: a call that held the model alone panicked, so it may have been part changed; the model was opened again from disk as its last commit left it (crash-only writes), and its open sandboxes were lost. If it cannot be opened again, `model_unavailable` instead |
| `rename_finished` | warn | `model`, `dir`: a rename of the model that a kill or a power cut had stopped was finished when the model opened |
| `unfinished_removed` | info | `dir`: the part-made folder of a model that a killed server was creating or importing was removed |
| `panic` | error | `message`, `location` (file:line), `thread`: logged for every panic, also those a call catches (which then log `internal_error` too) |
| `checkpoint` | info | `version`, `commits_folded`, `cubes_rewritten`, `seconds` |
| `checkpoint_failed` | warn | `problem`; the commit log still holds everything and the checkpoint is retried |
| `checkpoint_gave_way` | debug | `after_seconds`; a checkpoint stopped so a write could go first, and is made again at the next quiet moment |
| `loaded` | info | `niisa load`'s report: `cube`, `rows`, `refused`, cells before and after |
| `commits_kept` | info | `dir`, `version`: `niisa compile` kept committed changes across an additive model change |
| `commits_discarded` | warn | `dir`, `version`: `niisa compile --discard-commits` deleted committed changes |
| `memory` | info | `max_rss_mb` |
| `fatal` | error | `problem`, `exit_code`: the server is stopping (a start-up failure, or exit code 70: a panic outside any one model's call while the server could change models, so any model may be part changed; Niisa Control starts it again) |
| `shutdown` | info | `reason`: `input closed` (the client hung up), `signal` (with `signal`: SIGTERM, SIGINT or SIGHUP, and `abandoned_call: true` when a call was still running after the grace period), or `done` (a command finished) |

A run that ends in `shutdown` or `fatal` ended cleanly; any other last event means it was killed or crashed, and the next start says so.

## When a model cannot be opened, and safe mode

`niisa serve FOLDER --models` serves every model it can open. A model that cannot be opened (a damaged file, a commit that fails on replay, a bug that panics) is set aside: the error is printed and logged (`model_unavailable`), `describe_model` without a model lists it under `unavailable` with its problem, every call naming it answers `ModelUnavailable` with that problem, and its name stays taken. The other models are served as usual. A link that cannot be filled is logged (`links_not_filled`) and stops neither the server nor the other links.

`--safe` starts the server for looking, not changing: every model is opened read only (no lock, no state file, no checkpoint: nothing in the model folders changes), links between models are not filled, and calls are logged at debug level unless `--log-level` says otherwise. Reads, `explain_cell`, `drill_through`, `search_elements`, `list_functions`, `export` as text and batches of those answer as usual; everything else answers `SafeMode`, saying so. `initialize` and `describe_model` say the server is in safe mode. `--only MODEL` and `--skip MODEL` (repeatable, or comma-separated; model or folder names) open just those models, or all but those; the others are listed as left out. The Explorer's restart can start the server again without these flags (`normal: true`).

## Stopping the server

Closing the connection, SIGTERM, SIGINT (Ctrl-C) and SIGHUP all stop the server cleanly. A signal waits for the call in flight to finish and be answered, then the server exits with status 0. It waits at most `NIISA_STOP_GRACE_SECS` seconds (10 by default): a call still running then (a runaway rule, say) is abandoned and the server exits anyway, which is as safe as a crash, since a commit cut short is one that never finished. Nothing is lost: every commit is synced to `commits.log` before it is acknowledged, and the next start replays the log. Open sandboxes (uncommitted work) are discarded on any stop. SIGKILL or a crash cannot be caught; acknowledged commits survive it all the same, and the next start logs `previous_run_ended_uncleanly`.

## Audit times

Each commit record in `commits.log` carries `ts` and `run`, and `state.json` keeps them per version under `commits`, so a commit in the history can be matched with its log events.

## The call log

`NIISA_CALL_LOG=FILE` still writes one line per tool call (time, tool, server time, request and response sizes, error flag). Error calls also carry `error_kind` and `problem`. With `NIISA_CALL_LOG_ARGS=1` each line also carries the call's `arguments` (cut to 10,000 characters), enough to replay what an agent did. A cut value reads `{"truncated": true, "chars": N, "start": "..."}`.
