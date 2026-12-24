# niisa usability trial: friction log

Task: BRIEF.md (FY2027 group P&L budget with FX, three entities, AUD reporting).

## Friction points

### F1. README quick start shows model-building MCP calls that do not exist
- **Trying to:** learn how to build a P&L cube.
- **What happened:** README "Build a P&L cube in a few calls" lists `create_dimension`, `create_cube`, `query`. AGENTS.md says model building through the API is (planned) and lists no `query` tool (it is `read_cells` / `read_slice`).
- **Expected:** the quick start to show what works today (files + export + serve).
- **Got past it:** read AGENTS.md Part 2 and reference-foundation.md instead.
- **Cost:** moderate. **Category:** misleading doc

### F2. README/llms.txt point at `examples/` and an install command that are not available
- **Trying to:** find a runnable P&L example.
- **What happened:** README says "See examples/ for runnable versions"; llms.txt links Examples and an OpenAPI spec. Neither is in the docs I have; install command is a `TODO` placeholder.
- **Got past it:** generated `--preset tiny` sample and used its model.json as a template.
- **Cost:** moderate. **Category:** doc gap

### F3. Error contract described two different ways
- **What happened:** llms.txt says "Errors return a stable `code` and a `hint`"; AGENTS.md says `error`, `problem`, `valid_options`, `suggestion`.
- **Cost:** minor. **Category:** misleading doc

### F4. How to build a model is documented only for contributors
- **Trying to:** find the user path from "model files" to "server running".
- **What happened:** the only `generate -> export -> serve` instructions are in AGENTS.md Part 2 ("Contributing"), and the model file format is in reference-foundation.md, a document about the Python reference implementation (module tables, test files, Stage 1 eval harness). Nothing tells a user "write model.json + data/*.csv, run `niisa_ref export`, then `niisa serve DIR/engine`".
- **Got past it:** pieced it together from Part 2 + reference-foundation "Model format".
- **Cost:** moderate. **Category:** doc gap

### F5. `niisa --help` is a single usage line
- **What happened:** `niisa --help` and `niisa info` (no DIR) both print only `usage: niisa info|verify|bench|serve|load DIR [...]`. No description of what each subcommand does, or what DIR must be (model dir vs export dir).
- **Cost:** minor. **Category:** CLI ergonomics

### F6. No currency-translation guidance for the common "entity has a local currency" case
- **Trying to:** decide how to model local currency per entity.
- **What happened:** the docs show one FX pattern (the generated Finance cube with a Currency dimension and `[Reporting Amt] = [Local Amt] * FX![Rate]`). The sample gives entities a `Currency` attribute, but nothing says whether a rule can look up the rate through an entity attribute (it seems not: no attribute-to-element lookup in the rule language). Design doc lists "FX translation" as a standard function library item, but it is not available.
- **Got past it:** copied the sample pattern: a Currency dimension in the P&L cube; each entity enters at its own currency element. Nothing enforces that UK Ltd only enters under GBP.
- **Cost:** moderate. **Category:** missing feature / doc gap

### F7. `niisa verify` panics on a model with no data
- **Trying to:** check the freshly exported engine dir before serving.
- **What happened:** `niisa verify fy27/engine` printed build stats, then `thread 'main' panicked at src/main.rs:162:42: index out of bounds: the len is 3 but the index is 3`. `niisa verify --help` tries to open `--help/model.json`.
- **Expected:** "ok, 0 cells" (an empty model is the normal starting point when inputs arrive through MCP).
- **Got past it:** ignored it; `serve` works on the same dir.
- **Cost:** minor. **Category:** error message / CLI ergonomics

### F8. Sandbox `name` is not a handle; returned ids are unpredictable
- **Trying to:** run create_sandbox + write_cells + commit in one batch of calls.
- **What happened:** `create_sandbox {"name":"fx_load"}` then `write_cells {"sandbox":"fx_load"}` -> `ApiError: There is no open sandbox 'fx_load'. valid_options: ["sb1"]`. Re-running with `"sb1"` failed too: the next server gave `sb65`, later `sb193`, `sb257`, `sb129` (ids depend on hidden server state).
- **Expected:** the name I chose to be usable wherever a sandbox is asked for (AGENTS.md never says which field is the handle).
- **Got past it:** wrote a small driver (`work/drive.py`) that feeds calls one at a time and substitutes the id from the create_sandbox response. A host-native agent would read the id between calls, so this mostly hurts scripted/batched use, but the `name` field looks like a handle and is not.
- **Cost:** moderate. **Category:** MCP tool behaviour

### F9. Entity attributes in the sample's own format are silently dropped
- **Trying to:** give each entity a `Currency` attribute (copied from the generated tiny sample: `"elements": {"UK Ltd": {"attributes": {"Currency": "GBP"}}}`).
- **What happened:** `validate` and `export` said ok. Then `read_cells` on `#_Entity` -> `ModelError: There is no cube '#_Entity'`, and `read_slice ... "where": {"Currency":"GBP"}` -> `Dimension 'Entity' has no attributes`. The attributes must also be declared at dimension level, in a format no doc shows. Trial and error: `"attributes": {"Currency": {"type":"text"}}` and `{"Currency":"text"}` both give `Attribute 'Currency' of 'Entity' has kind None. valid_options: alias, text, numeric`; `{"Currency": {"kind": "text"}}` works.
- **Expected:** a warning when element attributes name an undeclared attribute; the declaration format in reference-foundation "Model format" (it only says "Element metadata can set ... attributes"); the generated sample to use the working form.
- **Got past it:** 3 attempts on a scratch copy (`work/attrtest`). The error's `valid_options` was what cracked it (but "kind None" hides that the key is `kind`).
- **Cost:** moderate. **Category:** model format / doc gap / error message

### F10. Any model.json change locks you out of the committed data; the suggested flag does not exist
- **Trying to:** add the (additive) Entity attributes to the model after steps 1-2 were committed, re-export, and keep the plan.
- **What happened:** `niisa_ref export fy27` silently rewrote engine/model.json next to the existing commits.log. `niisa serve` then refused: `Error: fy27/engine holds commits made with a different model.json or api.json; recompile with --discard-commits to start over, or restore the model files`. `niisa_ref export --discard-commits` -> `unrecognized arguments`; `niisa serve DIR --discard-commits` -> same error. No help text lists the flag.
- **Expected:** (a) export to warn before overwriting a dir that holds commits, (b) a working, documented way to carry data across a structure change (even a dump of committed inputs to CSV to re-load), (c) the error to name the actual command.
- **Got past it:** moved the old engine dir aside (`work/engine_v1_before_attributes`), exported fresh, replayed steps 1-2 through MCP from my saved call files. Only cheap because I had scripted every call; an agent that typed its budget in by hand would lose it.
- **Cost:** major. **Category:** missing feature / error message

### F11. Rate and mixed-currency totals are summed and shown as if meaningful
- **What happened:** FX spread response: `total_now: "12.000000"` for AUD rate at FY2027 (sum of 12 monthly rates). `read_cells` Group EBIT `Local Amt` returns `3480000.00` (AUD + GBP + USD added together). Nothing marks these as meaningless.
- **Expected:** a way to say "this measure does not consolidate over Time" or "Local Amt does not consolidate over Currency" (float types don't consolidate, but the FX rule needs a fixed rate; `~` weights are per element, not per measure).
- **Got past it:** wrote it into the Currency dimension description; readers must always pin Measure=AUD Amt for totals.
- **Cost:** minor. **Category:** missing feature

### F12. Nothing ties an entity to its currency
- **What happened:** probe `write_cells` UK Ltd / Currency=AUD / Local Amt = 100 was accepted (and would be translated at the AUD rate). `validate_sandbox` says "The model defines no validation rules yet".
- **Expected:** a validation rule or an attribute-driven constraint (Entity.Currency) - the design doc implies these.
- **Got past it:** discarded the probe; relied on discipline in the write scripts.
- **Cost:** moderate (silent wrong numbers). **Category:** missing feature

### F13. `read_slice` with `parent` hides the parent; how to show Group next to its entities isn't obvious
- **What happened:** `columns: {"dimension":"Entity","parent":"Group"}` gives AU/UK/US only. To get Group too I guessed `subset: "#_Group tree"` from the AGENTS.md list (`#_<root> tree`), which worked.
- **Cost:** minor. **Category:** doc gap

### F14. `compare_with` echoes a filter I didn't give, and cannot compare sandbox vs base
- **What happened:** `read_slice ... rows parent FY2027, compare_with {"Version":"Actual"}` -> response `"compare_with":{"Time":"FY2027","Version":"Actual"}` (the rows' parent leaks into it). With `{"Version":"Budget"}` the response says `{"Time":"FY2027"}`. For the what-if I wanted sandbox-vs-base by quarter; compare_with only compares slices.
- **Got past it:** `diff_sandbox` with `cells` (Group EBIT AUD for each quarter) does exactly this and is excellent - but I found it from the tool description, not AGENTS.md.
- **Cost:** minor. **Category:** MCP tool behaviour

### F15. Undocumented `niisa load` command
- **What happened:** the error from `niisa load fy27/engine --discard-commits` revealed `usage: niisa load DIR CUBE FILE.csv [--replace] [--strict]`. Not in any doc; no description of whether it commits, whether it goes through validation, or the CSV columns.
- **Cost:** minor (did not need it). **Category:** doc gap

### F16. The data-file side of the model format is unclear for "start empty"
- **What happened:** reference-foundation says a model dir holds model.json and `data/<Cube>.parquet` (or csv). It is not said whether data files are optional. (They are: a model with no data/ dir validated and exported fine.) Inspecting the sample's parquet needed pyarrow tricks (`to_pandas` fails: pandas not installed).
- **Cost:** minor. **Category:** doc gap

### F17. Harness note (not niisa): batched calls file can't thread ids; mcp_call `-` mode needs PYTHONUNBUFFERED
- **What happened:** my first driver hung for 2 minutes because mcp_call.py's stdout is block-buffered when piped.
- **Cost:** minor. **Category:** (trial harness)

## Things that worked well

- The tiny preset's model.json is a very good, readable template (FX cube, FX rule, weights with `-`).
- `validate` / `describe` / `export` are fast and quiet; the outline format with `-` for costs is intuitive, and EBIT came out right first time.
- The FX rule `[AUD Amt] = [Local Amt] * FX![Rate]` with Version in the FX cube "just worked": shared dimensions follow, `explain_cell` shows both inputs and the rule text.
- Spreads are excellent: `repeat` for the AUD 1.0 rate, `equal` for full-year Rent/Salaries, `proportional` with `shape_from` across a different Entity, Currency and Account (seasonal shape from AU Product Sales) all worked first time, totals exact to the cent, `new_cells` reported.
- `mode: "scale"` + `spread: proportional` on the US Revenue total did the +10% what-if in one cell write.
- `diff_sandbox` with `cells` gives sandbox vs base for any totals I name: perfect for a what-if.
- Error messages are mostly actionable: rule-calculated cell refused with "Write the rule's inputs instead"; unknown sandbox lists valid ids; bad attribute kind lists valid kinds.
- Server startup and every call were effectively instant; commits persist in the engine dir across server restarts with a clear recovery line on stderr.
