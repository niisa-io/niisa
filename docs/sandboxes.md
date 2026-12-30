# Sandboxes, commits and conflicts

How changes reach the model, what a sandbox sees while others commit, and how conflicts are resolved. This describes niisa as it is today.

## Two ways to save

**Through a sandbox** (planning work, what-ifs, anything to review first):

1. `create_sandbox` opens a private workspace on the committed model (the *base*). It can start from another sandbox (`from_sandbox`) or from the undo of an earlier version (`revert_version`). It returns the sandbox's id (`sb3`); if you gave it a `name`, any tool's `sandbox`, `from_sandbox` or `against` also takes the name (matched like element names, ignoring case and repeated spaces) while no other open sandbox has it. An id always wins over a name, a name two open sandboxes share is refused with their ids, and answers always show ids.
2. `write_cells` and the structure tools (`save_subset`, `save_rule`, `set_metadata`, `add_elements`, `add_dimension`, `add_attribute`, `add_cube`, `apply_model_document`, `undo_structure`) with `sandbox` change it. Reads with the same `sandbox` see the changes, with totals and rule results recalculated under the sandbox's own rules; nobody else does.
3. `diff_sandbox` lists what the sandbox changed, what changed in the base since it was opened, and conflicts; with `cells` and `cube` it compares chosen cells, such as Group EBIT. `validate_sandbox` runs the commit checks without committing.
4. `commit_sandbox` applies it to the base as one new version and closes it; `discard_sandbox` drops it.

**Directly**: `write_cells` without `sandbox` writes and commits in one step (a private sandbox, opened, written and committed). If any cell fails its checks, nothing is committed. With an `op_id`, a retried call returns the first call's result instead of writing again. Structure changes always need a sandbox.

## What a commit does

1. **Brings the sandbox up to date.** If anything was committed since the sandbox was opened, the commit first refreshes it, as `refresh_sandbox` does (see Conflicts). With no conflicts and no cleared inputs it goes on, and the answer gives `refreshed_from_version`. Otherwise the commit is refused, naming up to five of the cells, subsets or rules both changed, and the sandbox stays refreshed with its own values: read those cells, write them again if the base's value should change yours, and commit again. **The overwrite warning**: once a refresh, its own or `refresh_sandbox`, has found that the sandbox's values replace changes other commits made (cells both changed, definitions both changed, base inputs its rules now calculate), the sandbox keeps that list and its commit is refused, naming them (for example "1 cell changed by version 4 (sandbox sb2)"), until it is committed with `keep_mine: true` or discarded. Rewriting the cells does not clear it: `keep_mine` is the agent saying its values should win.
2. **Validates** that every write is still a valid input for its cell, and that alias attributes stay unique, unless `validate_sandbox` already passed for the same writes.
3. **Applies** the writes as one version: cells whose value is unchanged are skipped; every changed cell's old and new value, version, sandbox and `op_id` go into history (`explain_cell` shows it). Saved subsets, rules and labels are applied in the order they were saved; a sandbox whose rules or labels changed becomes the base's model (see Rules and labels below).
4. **Saves durably** (Rust server): one record in `commits.log`, flushed to disk, carrying the cells, spread patterns, structure changes (subsets, rules, labels), and the commit's time and server run.
5. **Answers** with the new version and the number of cells changed. A commit the agent was told succeeded is on disk.

Checkpoints later fold the log into the data files; a restart replays whatever the log holds.

## What a sandbox sees while others commit

A sandbox sees the base **as it was when the sandbox was opened**, until it is refreshed. A commit by another agent or a direct write by an integration does not change what the sandbox reads: its numbers stay consistent with what the agent has already seen. (The Rust engine keeps, per open sandbox, only the old values of cells the base changed; opening a sandbox copies nothing.)

Every response for a sandbox says where it stands:

```json
"context": {"state": "sandbox sb3", "base_version": 7, "branched_at_version": 5, "sandbox_writes": 12,
            "note": "The base has changed since this sandbox branched; refresh_sandbox to rebase."}
```

Reads without `sandbox` always see the latest committed data. Nothing refreshes a sandbox while it is open, except `commit_sandbox`, which refreshes it first: many agents committing to one model in turn need no `refresh_sandbox` call unless they changed the same cells.

## Conflicts

A **conflict** is a cell, a saved subset, a rule or an element's labels that both the sandbox and a later base commit changed.

- **Detected** by `diff_sandbox` (`base_changes_since_branch`, `conflicts`) at any time, by `validate_sandbox`, which reports a sandbox that is not current, and by `commit_sandbox`, which refreshes the sandbox and refuses only when it finds conflicts.
- **Resolved** by `refresh_sandbox`: the sandbox moves onto the current base and its own writes are replayed on top.
  - Cells only the base changed: the sandbox now sees the base's new values.
  - Cells both changed: **the sandbox's value wins**. Each is listed with both values, `{"cube", "cell", "base_now", "sandbox_keeps"}`, and the note says to write the cell again to change it. `conflicts_by_version` says which commits made them: `{"version", "sandbox", "cells"}` each. The sandbox now commits only with `keep_mine: true`.
  - Saved subsets, rules and labels both changed: the sandbox's definition wins, listed the same way.
  - Base inputs that the sandbox's rules now calculate (the base wrote them after the sandbox saved its rule): they are cleared in the sandbox, listed in `inputs_cleared` with the base's value, and committing clears them in the base. `diff_sandbox` shows them as changes.
  - The answer gives `rebased_from_version`, `rebased_to_version` and `base_changes_applied`.
- After a refresh the sandbox can commit (it is current again).

Things to know:

- **A sandbox stores the values it wrote, not the operations.** A write with `mode: "add"` or `"scale"`, or a spread onto a total, is kept as the resulting leaf values. A refresh replays those values: if the base changed the same cell, the sandbox's value stands; it does not re-apply "+10%" to the new base value. Write again after a refresh to re-apply an operation.
- **Conflicts are per cell.** If the sandbox spread 1,000 onto a total and the base later changed a different leaf under that total, there is no conflict, and after a refresh the total no longer equals 1,000. `diff_sandbox` with `cells` shows such effects.
- **Direct writes never conflict**: they apply to the latest base at once, so the last writer wins. Use a sandbox for work that must not overwrite others silently.
- **Several agents at once:** each can hold its own sandboxes, and conflicts are caught at commit. Reads, and writes into a sandbox, run beside each other; a commit, and a change to a model's structure, hold the model alone.

## Rules and labels

`save_rule` adds, replaces, moves or deletes a cube's rule; `set_metadata` changes descriptions, an element's unit, adds aliases, or changes the model's settings. Both work on the model document, as format 1 writes it (docs/model-format.md), and are checked by the same compiler as `niisa compile`, so the errors are the same.

- **A rule is named in its text** (`rule margin for all: ...`). Saving a rule with an existing name replaces that rule where it is; a new rule goes last. `before` puts it in front of another rule (the first rule whose target holds a cell wins). `name` with `delete: true` deletes one.
- **Inputs stay inputs.** A rule that would calculate a cell holding an input is refused, naming up to 10 cells. Clear them in the same sandbox (`write_cells` with `""`), then save the rule again.
- **A subset a rule targets** can be changed or deleted with `save_subset`; the rules compile again, with the same checks.
- **The sandbox gets its own model.** Its reads, writes and `explain_cell` use its rules and labels; the base and other sandboxes are unaffected. The Rust server gives the sandbox an engine of its own, derived from the cells it sees: rules that did not change, and read nothing that did, keep their results, and only the others are calculated again (on 10 million cells, about 8 seconds for a change that keeps the rules' results, against 18 to 22 for a full rebuild). It holds that much more memory while the sandbox is open. Committing makes that engine the base, adding the sandbox's own writes to it (well under a second). Sandboxes opened before the commit keep the model they branched from until they are refreshed.
- **Restarts** keep committed rules and labels: the server compiles the model document with the committed changes when it starts. `niisa model ENGINE_DIR --out DIR` writes them into the model document.

## Adding elements, dimensions, attributes and cubes

Four tools add structure, in a sandbox, through the same model document and compiler as rules and labels. They only add: nothing they do can lose a committed number.

- **`add_elements`** takes outline lines (two spaces per level, `-`, `~` or `*w ` weight prefixes). With `under`, the lines go below an existing total, relative to it (indent 0 is a child), last or behind the child `after` names; nested lines add a subtree. With `hierarchy`, they are a new outline with one top line, which may gather existing elements under new totals. With neither, they are standalone leaves. `metadata` gives new elements a type, unit, description or aliases. Refused: an existing element placed under an existing total (that changes a committed total), children for an existing leaf (its inputs would become a total), and anything else the additive check finds; the error lists each change. `move_element` makes those changes.
- **`add_dimension`** and **`add_cube`** take a dimension or cube object as format 1 writes it. A new cube starts empty; rules on it, or on other cubes reading it, work in the sandbox at once.
- **`add_attribute`** declares an attribute (text, alias, or numeric with a type). Write its values to the attribute cube `#_<Dimension>` in the same sandbox; alias values become names when the sandbox commits.
- **New elements grow rules.** A rule whose target covers the new element (directly, through a total, or through a subset such as "leaves below FX Translated") calculates it at once.
- **`undo_structure`** takes back the sandbox's latest structure changes (`steps`, default 1). Writes to elements or cubes they added are dropped and listed.
- **Ids follow commits.** A new element lists last in definition order (`#_All`); `add_elements` with `after` or `move_element` with `before` places it. Inside a sandbox, a later change, an undo or a refresh can renumber what the sandbox added; its writes follow by name, so nothing an agent sees changes.
- **Two sandboxes adding the same name** under the same total: the first to commit wins; the second cannot refresh until it takes that addition back with `undo_structure` (the error says so), after which its writes to the element apply as usual.
- **Revert** of a version that added things deletes them (listed as `structure_deleted`), through the delete tools, so their checks apply: a later rule, subset or link naming one refuses the undo and lists it. An addition a later version changed or wrote to stays (listed as `structure_kept`, with that version), as cells changed again are left; the cells the undone version wrote to it are emptied.
- **Large cubes:** a server starts with 64-bit cell keys when every cube fits. A change that makes a cube need more widens the server's keys to 128 bits (every engine is copied once, which takes about as long as loading it) and the call goes on; restarts then start with wide keys.

## A whole document at once

`apply_model_document` takes a complete model document: get the sandbox's with `describe_model` (`document: true`), change it, and pass it back. The server works out the difference and makes it as the structure changes above, listed in `changes`, all or nothing:

- new dimensions and cubes: `add_dimension`, `add_cube`;
- new attributes: `add_attribute`;
- new elements: `add_elements` under an existing total (behind the existing child they follow), as a new hierarchy, or as standalone leaves, with their metadata;
- subsets: `save_subset`, `delete_subset`; rules: `save_rule` (added, replaced, reordered with `before`), `delete_rule`;
- descriptions, units, settings, and aliases added: `set_metadata`. A `null` description, unit or settings counts as left out.

The same document again changes nothing (`changes: []`). `undo_structure` takes the changes back one at a time, and `diff_sandbox`, refresh, commit and revert treat them as if each tool had been called.

Refused, with nothing changed:

- anything the additive check refuses (an element removed or moved, a type changed), with its list;
- what the tools above cannot make. The error names each part, such as `element 'Revenue' of 'Account'` or `dimension 'Account': default`. Examples: a new element before a total's first existing child, an alias removed, a dimension's default changed, a new total given only in `consolidations`;
- something this sandbox added and the document leaves out: take it back with `undo_structure` instead;
- a document the compiler refuses, with the compiler's error, or one whose `format` differs from the model's.

## Undo

`create_sandbox` with `revert_version: N` opens a sandbox holding the writes that put back what version N changed, for cells no later version changed (those are listed as skipped), and the subsets, rules and labels version N replaced (a rule it added is deleted). What version N added (cubes, dimensions, elements, attributes) is deleted, unless a later version changed it or wrote to it. A value written after version N that the undo rounds, moves or clears (undoing a widening to 4 decimals rounds a later 1.2345 to 1.23) is named in the answer (`later_values_changed`, with the version that wrote it). A version that was itself an undo or a restore cannot be undone: that would make the undone changes again, which may clash with what changed since (refused, pointing to `restore_version` of the version just before it). Review it, then commit: the undo is a new version, and history keeps both.

## Going back to an earlier version

`create_sandbox` with `restore_version: N` opens a sandbox holding the whole model as it was at version N (0 is the model as loaded): every structure change since is taken back, last first, and every cell changed since takes its value at N. What was added since is deleted through the delete tools (`structure_deleted`), so their checks apply; the parts of a dimension added since go with it. Cubes, elements and other objects deleted since come back, with their cells. Review it with `diff_sandbox`, then commit: the restore is a new version, and history keeps everything after N, so a restore can itself be restored past. Deleted objects stay hidden, as after any delete, under names of their own.

Cost: a restore replays the model once for each change since N that deletes something or brings a name back, and once for each run of other changes. A restore commits every change it took back, so restoring back past an earlier restore takes that one's changes back as well: each restore past restores grows the work (about threefold a time in the tests). Measured at full size with the remodelling work; a restore that skips straight past an earlier one is the fix if it matters.

## Stops and restarts

Committed work survives any stop of the server process, including a kill or a crash. An open sandbox comes back after any stop as its last answered call left them (its writes, spreads, spread patterns, op_id answers and structure changes, its own model rebuilt at the start), reading the model as at the version it stands on even when others have committed since. If the model's structure changed since it opened, it comes back refreshed onto the model as it is now, as `refresh_sandbox` would: its values win, a cell or definition others changed since is flagged so its commit needs `keep_mine`, and writes to objects deleted since are dropped (the server log says so: `sandbox_refreshed_at_restore`). A sandbox that brought back cells a remove set aside does not come back; values brought in through links from other models come back as those models hold them now. Each sandbox is kept in a file beside the model, flushed to the disk within a second, so a power cut can lose up to the last second of sandbox writes. A sandbox with structure changes makes the start longer by about the time its own model took to build. A stop signal (SIGTERM, SIGINT, SIGHUP) lets the call in flight finish and be answered first (docs/logging.md).
