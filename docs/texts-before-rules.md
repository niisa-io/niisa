# Text cells before rules: every rule worked out once when an engine is built

**Design, for the user's approval (Dec 2).** Fix 1 of the sandbox slowness found Dec 2. Fix 2 (label-only changes without a rebuild) is at the end, as a sketch for its own decision.

## The problem, measured

A new engine is built, every rule worked out, and only then given the text cells its rules read (`Api::feed_base_texts`, `feed_texts_with`, `api.rs:1282`). The text cells arrive as a write (`Engine::write_texts`, `engine.rs:2395`): the totals cache is cleared and a second round of calculation runs, in which most totals are added up by scanning every stored cell (`LeafStore::weighted_sum`).

Measured on a copy of niisa-sales on the test server (`NIISA_DERIVE_LOG=1`, `perf`):

| | Now (3 runs) | Text cells first (trial, 3 runs) |
|---|---|---|
| The text step on its own | 34.4 to 36.7 s | (folded into the one calculation) |
| Server start | 49.2 to 51.5 s | 23.6 to 25.6 s |
| One sandbox structure change (`set_metadata`) | 48.9 to 49.3 s | 23.4 to 24.4 s |
| Commit | 4.7 to 4.9 s | 4.4 to 4.6 s |

Accuracy, the trial against now: every cell of every cube, rule results included, dumped as the server opens the model, compared line by line: niisa-sales 14 of 14 cubes, niisa-finance 14, niisa-hr 7, niisa-retail 27, niisa-orders-100k 1: **0 differences**. The plain check (`niisa audit`) passes both ways on finance, hr, retail and orders-100k (niisa-sales does not finish within an hour either way: a separate problem).

Not yet proven: the rebuild path. The comparison covered how a model opens, not a sandbox rebuilt by a structure change and then committed. That is part of the gate below.

## The fix

An engine is given its text cells (and the aliases text resolves through) before its rules are worked out, so each rule is worked out once, with the right text.

- `Engine::load_waiting(dir, model, overrides)`: the engine built (cells, views) but no rule worked out, marked waiting.
- `Engine::give_texts(texts)`: on a waiting engine, the text cells stored as they are (no propagation), text cells counted as drivers when finding the cells rules make (`atom_candidates`, `other_cube_candidates`: today they are left out there because an engine never has text yet), then every rule worked out once and the recursive rules settled. On any other engine it is `write_texts` as today.
- Callers that feed text right after building use the waiting build:
  - server start (`main.rs` `open`);
  - a sandbox's own engine from a structure change (`build_side`, `structure.rs:1820` and `:1859`) and its install (`write.rs:707`);
  - a commit that rebuilds in the base (`write.rs:2112`).
- Everything else (`derive`, which works out only the rules a change touches; tests; command-line tools) keeps `load_with` as today.
- A waiting engine refuses to answer anything until it is given its text (a check at the engine's read entry points, so a missed caller fails loudly in tests instead of giving numbers without rules).
- `build_side`'s check for inputs a stetting rule would hide (`engine.stets`, `structure.rs:1824`) runs once the engine is complete. Today it runs before the text cells arrive, so a stet condition that reads text is judged without it; this is a change in a corner case, covered by a test.

## Accuracy

- New test: a model whose rules read text (lookups, text conditions, a stet on text) opened the new way and the old way (`NIISA_TEXTS_AFTER=1`, kept for the comparison only), every cell equal; the same after a structure change in a sandbox and its commit.
- The existing text tests (`test_rules_4b3a`, `test_text_cells`, `test_rust_lookup_discovery`, `test_sandbox_text_renumber`) and the full slow suite.
- Planted bug: text cells left out as drivers must fail the new test.
- Gate on the test server, on copies of the five local models: the line-by-line comparison of every cube on open, **and** after a sandbox structure change plus commit; the plain check on the four that finish.

## Expected effect

About 25 s off every server start and every sandbox structure change of niisa-sales (49 s to 24 s), for any model whose rules read text; none for models without such rules. Merged only if the test-server gate shows it beyond the run-to-run spread (1 to 2 s).

## Not in this fix (measured, causes not yet pinned down)

- The remaining ~24 s: build 8.4 s; settle 13.3 s, which works out the whole model a second time (3.7 million rule cells) for the `prev()` chains, 9.1 s of it finding the cells; inside the work, 28% of CPU adding up totals by full scans and 23% comparing text in rule conditions (`text_is`, `engine.rs:2432`: a lock on the shared string table and both strings normalised, per cell).
- The swarm's ~4.5 s per sandbox write outside the timed call (queue times being measured).

## Fix 2, sketch for its own decision: label-only changes without a rebuild

A `set_metadata` that sets only descriptions changes no number, so it needs no rebuild:
- In a sandbox: the change is recorded in the sandbox's structure list (so a later real change replays it) and applied to the sandbox's view of the model's labels; no engine is built. A sandbox with its own engine has the label applied to that engine's meta and document directly.
- At commit: applied to the base's meta and model document, logged as today, no rebuild.
- Effect: a description change in milliseconds instead of a rebuild (24 s after fix 1, 49 s now, on niisa-sales).
- **As built (branch `labels-without-rebuild`, Dec 2):**
  - Which changes: `set_metadata` setting only `description` (of the model, a cube, a dimension or an element). Units, aliases, defaults, display aliases, settings and types keep the rebuild: aliases resolve names in rules and links, settings change behaviour, types change cells.
  - Only where the sandbox sees the base's model as it is now (no engine of its own, or its own engine with no base structure change since it branched). A rebuild also brings a sandbox's own model up to the base, as the reference does, so a sandbox that is behind still rebuilds.
  - The operation goes into the sandbox's structure list as today (a later rebuild replays it; `diff_sandbox`, `undo_structure` and Activity list it), its "was" worked out from the base's document and the sandbox's earlier operations, as a rebuild does.
  - A sandbox with its own engine has the description set in that engine's meta and document. Otherwise `Api::enter` applies the sandbox's descriptions to the meta it sees for each of its calls and `leave` puts them back (a base's old engine kept for sandboxes is shared by them, so nothing is copied or kept there); such a sandbox's reads take the model alone (`Server::can_share`).
  - The plan pass leaves them alone (it changes nothing).
  - Commit: the descriptions are set in the base's meta and model document and logged as today (`commit_structure`), with no rebuild. A restart compiles them from the document.
  - Measured (niisa-sales, the test server, 3 runs): a description change 47.2 to 48.3 s before, 0.00 s after.

## Also: a bug found on the way

`set_metadata` with a description on an attribute dimension (`#_Month_`) panics (`structure.rs:524`, `expect("checked before")`); the crash-only reopen then loses every open sandbox of the model. Fix: refuse it with a clear message (attribute dimensions are not in the model document). Separately worth deciding: whether a panic in one call should cost other open sandboxes.
