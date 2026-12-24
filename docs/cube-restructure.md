# Remodelling: changing a cube's dimensions, and the checks behind it

**Design (Dec 5), approved by the user on Dec 5 with all five decisions as recommended.** Roadmap Order item 9 (altering a cube's dimensions), in Release 1's scope. The user, Dec 5: "Flexible modelling is crucial in the design stage of a model", and all of it "needs to be fully accessible by agents". This document has two parts:

1. **What works today**, checked by driving the release build through agent tools only (no internal calls), and the fixes needed before anything new is built.
2. **The design** for adding, removing, reordering and replacing a cube's dimensions.

## 1. What works today (checked Dec 5)

The check is a probe script that builds a small sales model through MCP (`create_model`, `add_dimension`, `add_cube`, `write_cells`), then remodels it as an agent would. Each change is made in a sandbox, read back there, committed, read back in the base, and read again after a server restart. The build is main 19e2e63 with #185 and #193.

### Element remodelling: works

| Change | Tool | Result |
|---|---|---|
| Widen a type, fixed(2) to fixed(4) | `set_metadata type` | works; 4 decimals accepted in the same sandbox |
| Narrow a type | `set_metadata type` (+ `round`) | refused where values have more decimals; `round: true` rounds |
| Number to text, text to number | `set_metadata type` (+ `clear`) | works; text that is not a number is refused unless `clear: true` |
| Change a weight (P2 at -1) | `move_element` from = to, `weight` | works |
| Leaf to total, its data kept | `add_elements under` a leaf + `move_to` | works; refused without `move_to` or `clear` |
| Total to leaf | `move_element` of each child out | works; the leaf then takes input |
| Move a total under a new total (a level change) | `add_elements` + `move_element` | works |
| A text type on a summed leaf, on a total, on a rule's target | `set_metadata type` | refused, with a clear reason |
| All of the above after a restart | | values all correct |

**Gaps:**

- **G1: an element's type does nothing unless the cube lists the dimension in `type_dimensions`, and nothing says so.** `set_metadata` answered "set", `type: fixed(4)`, and committed, but the cube's cells stayed fixed(2). That cube had no `type_dimensions`. An agent can only set `type_dimensions` in `add_cube`; `set_metadata` refuses it. **Fix:** `set_metadata` takes `type_dimensions` for a cube (a structure change, checked like a type change). An element type that no cube uses gets a warning in the answer naming the cubes and how to make them use it.
- **G2: `move_element` cannot put an element under a leaf that holds data.** It says to use element type changes instead. **Fix:** `move_element` takes the same `move_to` / `clear` as `add_elements`, so either path works. *Done (Dec 5, branch fix-move-under-data):* `move_to` names the element moved, which must be a leaf. Where it holds a committed value already, the move is refused with the cells listed: values are never added together or overwritten. `move_to` is refused when the sandbox has written that element already; a write to it after the move stays through a refresh, and a commit since that wrote it where the inputs would go makes the refresh refuse. Without `move_to` or `clear`, a leaf holding inputs is refused with the cells listed, as `add_elements` does.
- **G3 (known since Nov 24):** total to leaf cannot keep the total's value as the leaf's input. **Fix:** `keep_value: true` on the last child's move. *Done (Dec 5, branch fix-move-under-data):* the total's values, as the sandbox reads them just before the move (rule results under it included; fixed numbers only), are written to it as inputs under `#kept`. Cells a rule calculates once it is a leaf are left to the rule and counted (`values_left_to_rules`). They are a snapshot: a refresh keeps them as read at the move. `undo_structure` takes them back with the move. Two older bugs this exposed are fixed in both engines: a commit recorded no history for a total made a leaf whose new input equalled its old total, so a revert could not take it back; and a revert's clears on a cell that is a total again failed validation.
- **G4 (found Dec 5, fixed Dec 6, branch grow-twice): a leaf that becomes a total twice in one sandbox.** `add_elements` with `move_to` under E3 makes E3 a total and moves its inputs to the new E7; a later `add_elements` or `move_element` under E7 in the same sandbox, with `move_to` or `clear`, is refused with "targets consolidated elements" (both engines, on main too). The grow step only treats a parent as a leaf if it is a leaf in the base, so E7 (new in the sandbox), or a total `keep_value` made a leaf, is not grown and its inputs stay on what is now a total. It refuses rather than writes wrong values. **Fix:** leaf-ness is decided at each operation's place in the sandbox's sequence (an element new in the sandbox, or a total an earlier delete or move may have left childless, is looked up in the document as the operations before it leave it; the rest as the base has it, so a load's adds under base totals cost the same). A value `keep_value` kept on a total that a later operation grows is moved on by the grow, not dropped. Found with it, on main too: a value the sandbox wrote on a leaf it then grew with `move_to` went back to the base's value at the sandbox's next structure step, and that was committed, silently. The grow now moves such a value as the sandbox's own write (its op_id), so later steps keep it. Undoing the grow itself drops the moved write with the child it was on (the leaf shows the base's value again). Leaf-ness is followed step by step (children added and taken away by name), the dimension built from the document only after a delete, restore, rename or new dimension, so inserting a level over 20,000 elements takes as long as before (7.0 s, debug build). Also fixed: the reference's move_element answer listed no totals_changed for an element new in the sandbox (it looked it up by an id the next compile can change).
- **Rust read the base's model inside a sandbox call (found Dec 5, fixed on branch rule-area-report).** Calls entered in a sandbox (`set_metadata`, `add_elements`, ...) have the sandbox's meta swapped in; code that took the Side's meta then read the base's. `set_metadata` on a dimension or element the sandbox added was refused (the reference accepts it), and a second `add_elements` listed the first one's elements as added again. One helper now gives the meta a sandbox sees. Test: `tests/test_sandbox_meta_parity.py`.

### Renames with other sandboxes open: mostly works

- A sandbox writing under the old names, while another renames the element, the cube and a dimension and commits first: its writes land under the new names, whether it commits with or without a refresh. After a refresh it sees the new names (before one, the old, as intended).
- A rename and then writes under the new name in the same sandbox, a second rename of the cube, commit and restart: all correct, and the rule still calculates.

**Bug:**

- **B1: two sandboxes renaming the same element to different names both "commit".** A renames P2 to G1 and commits; B renames P2 to G2 and commits with `structure_changes: 1`. The element ends up G1: B's rename is lost, and nothing tells B. **Fix:** a rename whose object was renamed or deleted since the sandbox opened is a conflict. `refresh_sandbox` and `commit_sandbox` refuse it and name the other commit and the object's current name; the agent undoes or re-renames it. The same rule covers two sandboxes deleting the same object, or one deleting what the other renames.

### Deleting and re-creating under the same name: broken

A deleted cube, dimension, element or attribute stays in the model, hidden, so its history and a revert still work. **But it keeps its name:**

- **B2: `add_cube` with a deleted cube's name is refused** ("There is already a cube 'Orders'"), while reads say "There is no cube 'Orders'". Renaming another cube to that name is refused too. The same holds for **dimensions** (`add_dimension`) and **attributes** (`add_attribute`). For **elements**, `add_elements` fails with an internal message ("listed as deleted and is in the dimension too… take it out of 'deleted_elements'").
- **B3: `delete_attribute` failed** with "The picklist of subset '#_Default' of '#_Product_' names 'Colour'". This was in a model with earlier renames and a deleted element in the same dimension. On a fresh model it works, so the trigger is in that history. Cause to be found first.

**Fix (B2), as #191 did for a renamed cube's old name:** a deleted object gives up its name. It keeps its id, cells and history under the id, and the model document holds it under an internal name (`Orders~deleted~15`, the version that deleted it), so nothing can address it. A new object under the old name is a new object: new id, its own data file (`stem~id`, as #191), no cells or history from the old one. Reverting the delete brings the old object back under its name if the name is free. If it is not, the revert is refused and names the object holding the name: rename that one first, or give `revert_version` a `rename_to` for the restored object. Sandboxes opened before the delete that wrote to the old object get a conflict on refresh or commit ("cube 'Orders' was deleted in version 15"). Their writes never land in the new object.

### Fix order

B1, B2 and B3 are bugs and come first, ahead of the new tool, with G1. G2 and G3 are small and go with them. Each fix is in both engines, with a test in the probe's shape: agent tools only, in a sandbox, after a commit, after a restart, and with a second sandbox open. The probe becomes a test file (`tests/test_rust_remodel_agent.py`) so these paths stay checked.

## 2. Changing a cube's dimensions

### One tool: `restructure_cube`

Agent-first, in a sandbox, like every structure call. One call takes a list of steps for one cube, applied in order:

```json
{"tool": "restructure_cube", "arguments": {"sandbox": "sb4", "cube": "Sales", "steps": [
  {"add": "Currency", "at": "AUD", "position": 3},
  {"remove": "Channel", "keep": "sum"},
  {"replace": "Customer", "with": "Customer Group", "map": {"attribute": "Group"}},
  {"order": ["Version", "Product", "Month", "Currency", "Customer Group", "Sales Measure"]}
]}}
```

- **add** a dimension. The cube's existing cells go onto one element of it (`at`); see *Defaults* below. `position` places it in the cube's order (default last).
- **remove** a dimension, with `keep`:
  - `"sum"`: each remaining cell gets the sum over the removed dimension's leaves (by weight, as its top total sums them);
  - an element name: that element's slice is kept and the rest is dropped (the answer counts the dropped input cells).
- **replace** a dimension with another, mapping each old leaf to a new leaf: by an attribute of the old dimension that names new elements (`{"attribute": "Group"}`), by the same name (`"same"`), or by a list of pairs. Old leaves that map to the same new leaf are summed. Old leaves with no mapping are refused, listed, unless `unmapped: "drop"`. This covers moving a cube from Customer to Customer Group, or swapping a dimension for a redesigned copy of it. A rename alone is still `rename` (model-wide).
- **order**: the cube's dimension order, as agents and people see it (`describe_model`, `export`, load file columns, the Explorer's default layout). It is metadata and changes nothing else. Cells are addressed by dimension name, so no call breaks. The storage order stays the engine's choice: it is fixed when the cube is built and may later be tuned in the background (design doc, Nov 13); it is never a user setting. *Done (Dec 5, branch restructure-order): a cube's `order` in the model document (absent: as stored), set by a `restructure_cube` order step as a label change (no rebuild, as descriptions); `describe_model` and export columns follow it, the Explorer through `describe_model`; dimension renames rewrite it; revert and restore carry it. Cell objects in answers (`read_cells`, `diff_sandbox`) keep the stored order: they are keyed by name. The other kinds are refused as not built yet.*

The answer, and `diff_sandbox` afterwards, says for each step:

- cells moved, summed and dropped, with a sample;
- rules rewritten (old and new text), and rules whose area grew (a rule on the cube now covers every element of the added dimension);
- links, subsets and views changed or in the way;
- other open sandboxes with writes to the cube.

Nothing is changed in the base until `commit_sandbox`. `undo_structure` takes steps back in the sandbox.

### Defaults (the user's suggestion, Dec 5)

The user suggested that the engine assume a default element rather than make a user set one, for example the first leaf. **Recommended: yes, with one rule used everywhere, and the choice always shown.**

The engine already assumes a default when *reading*: a cell that leaves out a dimension reads that dimension's `default`, or else the top of its first hierarchy, or else its one top element. A restructure must use the **same** element. Otherwise the data lands on one element while every reader that leaves the dimension out reads another, and the cube looks empty to them. So:

- **add** without `at`: the data goes where a read without that dimension looks:
  - the dimension's default if it has one;
  - else the top of its first hierarchy (the data lands on its first leaf in outline order, so the top total shows it);
  - else, for a flat dimension, its first element, which the engine then **records as the dimension's default**, so readers find it and `describe_model` shows it.
- **remove** without `keep`: `"sum"` where the dimension has a top total (nothing is lost for anyone reading totals). Where it has none (a flat Version or Scenario), summing makes no sense and keeping one slice drops data, so the call is refused and asks for `keep`. That is the one place a silent assumption would lose data.
- Every assumed choice is stated in the answer ("placed on 'Actual': the first element of 'Version', now its default; give `at` to choose another") and in `diff_sandbox`. Commit is the confirmation, and revert undoes it.

Why not the first leaf alone: for Time it is the first month of the first year, and for Version usually Actual. Either can be wrong for the data at hand, and readers that leave the dimension out would read the top or the default, not that leaf. Following the read rule keeps the existing reports unchanged, and the first leaf is still what a dimension without a default or hierarchy gets.

### What follows a restructure

| Depends on the cube | add | remove | replace |
|---|---|---|---|
| Its own rules | unchanged; each now covers every element of the new dimension (reported with the cell count; narrow it with a `[Dim:el]` in the target if wanted) | references naming the kept element or the top total lose that qualifier; any other reference is refused, listed | references to old leaves are rewritten to the mapped new leaf; others refused, listed |
| Other cubes' rules reading it | references that leave the new dimension out read the default (above), so values are unchanged; listed | references naming the removed dimension: as for own rules | as for own rules |
| Links from other models, reading it | as for rules: unchanged values, listed | refused while any link in another model reads the cube (Dec 7, as for add; the user, Dec 7: links stay refused) | the map is rewritten where it can be (same names), otherwise refused, listed |
| Its spread patterns, stet companions (`#_input_` cubes), text cells, cell history | restructured with the cube in the same step | | |
| Saved views and Explorer layouts naming the dimension | the dimension added to the titles at its default | the dimension dropped | the dimension swapped |

A refusal lists every dependent, as other deletes do. Attribute cubes (`#_Dim`) and link cubes cannot be restructured, since the engine builds them.

### Rules follow every remodelling change (the user, Dec 5)

Rules are where a remodel most often breaks a model quietly, so rules have one principle for every change, element or cube:

- **rewritten where the meaning is exact;**
- **refused, listed, where it is not;**
- **never left to read something else.**

The answer and `diff_sandbox` show each rewritten rule's old and new text, and each rule whose calculated area changed, with a cell count. After the change the sandbox recalculates the rules it touched, so the agent reads the new values before committing.

**Element changes (most of this is built; listed so the fixes keep it):**

| Change | What rules get |
|---|---|
| Rename an element, dimension, cube or attribute | rule text rewritten wherever it names it (built, 8b.1; checked in the probe) |
| Delete an element, cube, dimension or attribute | refused while a rule names it (built) |
| Type to text | refused for a rule's target, since rules cannot calculate text (built; checked in the probe) |
| Leaf to total, total to leaf | a rule `for leaves` now covers the new leaves and no longer the new total, and the reverse. *Done (Dec 5, branch rule-area-report):* `add_elements` and `move_element` list each rule and element whose area changed (`rules_area_changed`), with the cells it covers at the element before and after: the other dimensions at the leaves the rule's target allows, counted from the model, not the data, so both engines give the same number. A rule that would now calculate cells holding inputs is refused, as for a new rule (this was already so). |
| Weight change, move | totals change; rules reading those totals are listed as affected (values only, no text change) |

**Cube restructure, by kind of reference.** Rules name a dimension in more ways than `[Dim:el]`, and each is handled:

| Reference in a rule | add | remove (`keep` an element, or `sum`) | replace |
|---|---|---|---|
| `[Dim:el]` in a target or a reference | n/a | dropped where `el` is the kept element (or the top, with `sum`); otherwise refused | `el` rewritten to its mapped leaf; a total refused unless the same total exists in the new dimension |
| A condition, `if(Dim = "el", …)` | n/a | the condition becomes true or false for the kept slice and is simplified; refused with `sum`, which has no one element | rewritten through the map |
| `prev(Dim)`, `next(Dim)`, `lastleaf`, `avgleaves`, `countleaves` along the dimension | n/a | refused: the order they walk is gone | refused unless the new dimension has the same leaves in the same order (`"same"` map) |
| Lookups through the dimension's attributes, `attr(Dim, …)` | n/a | refused | rewritten when the new dimension has the attribute, else refused |
| A rule with no mention of the dimension | now covers every element of the added dimension; listed with its cell count; the answer suggests `[Dim:at]` in the target if it should calculate one slice only | unchanged | unchanged |
| Other cubes' rules reading this cube | references leaving the new dimension out read its default, so values stay the same; listed | as for the cube's own rules | as for the cube's own rules |
| `stet` and `input()` | the companion cube's held inputs restructure with the cube in the same step | | |

A rule refused here is never changed by the engine. The agent edits it with `save_rule` in the same sandbox (or deletes it), then repeats the step. So a restructure plus its rule fixes is still one reviewable commit. The reference engine and the Rust engine must rewrite to the same text, and a parity test checks it.

### Sandboxes, commit and revert

- **In the sandbox:** the restructure builds the cube's new form beside the old one, as structure calls already do (5b.1: plan alone, rebuild beside readers, publish alone). Reads of the base keep answering during the rebuild.
- **On commit:** the cube's new form becomes the base in one version, attributed (who, which sandbox, which steps) and listed by `activity`.
- **The old form is kept, but on disk only.** The commit keeps the old cube as a hidden object (as `delete_cube` does) whose cells are written to its own file and released from memory. Keeping a second copy in memory would double the cube's memory, which at full size is 1.2 GB for Monthly Sales. `explain_cell` and `activity` follow a cell's history back across the restructure through the hidden object.
- **Revert** (`create_sandbox revert_version N`) puts the old form back exactly, every cell as it was, by reading the hidden object's file. It is not an inverse calculation, which a sum cannot have.
- **Other open sandboxes with writes to the cube**, on their next refresh or commit:
  - writes translated exactly are kept: an added dimension puts them on `at`; a kept slice keeps its own writes; a replaced dimension maps them;
  - any other write is a conflict, listed with its cell: writes to a dropped slice, or under a summed dimension (one leaf's value cannot become a sum).

  The agent decides; nothing is silently dropped or summed. Refusing the restructure while other sandboxes hold writes was the other option. It would block a modeller behind any long-running agent, so it is not recommended.

### Large cubes

A restructure touches every cell of the cube, so it reads and writes cell by cell in chunks, never holding two full copies at once, as `load_data` does, and reports progress through `activity`. The work budget applies (300 s by default); a larger cube runs as a batch job in its sandbox. Before building, a measurement at full size on the test server: add Currency to Monthly Sales (72.9M cells), then remove it, recording time and peak memory against the base. As with every engine change, it is built only if its cost is measured and acceptable.

### Both engines, and tests

Built in the Rust engine and the Python reference, checked against each other on scripted restructures (parity tests), then:

- a random test that restructures a cube with rules, links, stet cells and text cells, reverts, and compares every cell;
- restarts and checkpoints after each kind of step;
- a full-size run on the test server.

`docs/tools.md` gets the tool and the defaults; the Explorer's cube right-click menu offers it later, through the same call.

## Commits and rolling back (the user, Dec 5)

### What a commit is today

Every commit is one model version, whatever it holds: data, structure, or both from one sandbox. It is attributed (who, which sandbox, which call) and listed by `activity`. It is written to the commit log before it is answered, so it survives a crash. History keeps each cell's earlier values by version, and the model document's earlier forms. A restructure commits the same way: one version holding the new form of the cube, with the old form kept hidden on disk (above).

### What rolling back does today (checked Dec 5, agent tools only)

There is one rollback tool, and it **undoes one commit**: `create_sandbox` with `revert_version: N` holds what commit N changed, reversed; diff, then commit it as a new version. Checked:

- **Undoing a rename** after later writes under the new name: the name goes back and the later values stay. Correct.
- **Undoing a type widening** after a later write with 4 decimals: the value is rounded back to 2 decimals. `diff_sandbox` shows the cell, but the answer does not say a later value is rounded.
- **Undoing a cube's creation** after it got data and a rule elsewhere read it: the cube is kept ("deleting them comes with 8b", now out of date, since deletes exist). The rule reading it is not mentioned.
- **Going back to an earlier model is not possible.** Undoing each later commit in turn does not get there:
  - an undo skips what later commits changed again (correct for one commit, wrong for going back);
  - additions are kept;
  - undoing an undo applies the change again.

  After undoing all eleven later commits one by one, the model still had the renamed element and the added cube.

### Design: going back to version N

*Done (branch revert-later-values, Dec 5): `restore_version`, as below; see docs/sandboxes.md for how it works and its cost. Sandboxes open during a restore follow the rules for any commit (their writes on deleted objects are dropped and listed at refresh). Not done: refusing a restore that deletes an object another model's link reads.*

- **`create_sandbox` with `restore_version: N`.** One sandbox whose model is the model as it was at version N:
  - its document (dimensions, elements, cubes in their earlier form, rules, subsets, links);
  - every input cell's value at N.

  `diff_sandbox` lists everything that differs from now (structure and cells, with counts). Commit it, and the model is as at N, as a **new** version. History keeps everything after N, so a restore can itself be undone or restored past.
- **How:** the document at N is in the structure history; cell values at N come from the cell history, as a sandbox already reads values at its pinned version; a restructured or deleted cube's earlier form comes from its hidden object.
- **Objects made after N** are deleted by the restore, with the usual dependency check; anything outside the model that reads them (another model's link) is refused and listed. **Names taken since** by other objects: refused with `rename_to`, as for a revert of a delete.
- **Sandboxes open during a restore:** on their next refresh or commit, their writes are translated if their cells still exist at N; otherwise each is a conflict, listed.
- **Fixes to `revert_version` (undo one commit):**
  - an undone addition is deleted, not kept (the dependency check applies: a later rule reading the cube refuses the undo and is listed). An addition a later commit changed or wrote to stays, listed with that version (the user, Dec 5). *Done (branch revert-fixes).*
  - a later value that the undo rounds or clears is named in the answer, not only in the diff. *Done (branch revert-later-values): `later_values_changed`, each with the version that wrote it.*
  - undoing an undo is refused with a pointer to the commit it undid ("version 5 undid version 3: undo 3 again with `restore_version 2`"). *Done: refused (#206); the hint points to `restore_version` of the version before the undo (branch revert-later-values), and an undo of a restore is refused the same way.*
- **Named points** (later, small): `label_version` gives a version a name, such as "before restructure", and `restore_version` takes the name. Labels show in `activity` and the Explorer.

## Order of work

1. **Fixes:** B1 (conflicting renames), B2 (names freed by deletes, for all four kinds), B3 (attribute delete), G1 (`type_dimensions` through `set_metadata`, warning on unused element types), G2, G3, and the rule-area report for leaf-to-total and total-to-leaf changes. The probe becomes a test file. One PR each for B1, B2 and B3; the rest together.
2. **Rollback:** the `revert_version` fixes, then `restore_version` (going back to version N), since every remodelling step relies on getting back safely.
3. **Measurement:** time and memory of rebuilding Monthly Sales with one more dimension, at full size.
4. **`restructure_cube`:** order first (metadata only), then add, remove, replace; dependents and sandboxes with each. Each kind is checked with `restore_version` across it. *order done (branch restructure-order); add built (branch restructure-add, Dec 6), in a sandbox, both engines: the cells go to `at`, other cubes' rules that read the cube are pinned to read what they read, history, spread patterns and stale sandboxes' writes follow, and undo, revert and restore take it back. It persists without rewriting the cube at commit: the commit records the reshape (state.json keeps the list), and anything written before it (base and segment files, numbers and texts, the log, history files) is read through it into the new shape; a base written afterwards is stamped past it. Next: the full-size measurement of add on the test server (Monthly Sales, 72.9M cells), then remove and replace, the user's call on the numbers. Remove with `sum` is not one-to-one, so it will need a checkpoint at commit rather than read-through. Remove with `keep` built (branch restructure-remove, Dec 7), in a sandbox, both engines, in a call of its own: `keep` must be a leaf; rules that name it lose that item (`[Version:Budget, Revenue]` reads `[Revenue]`), and every other use of the dimension (rules that calculate or read its other elements, follow it with prev/next, look along it, read its attributes, or read another cube at the cell's own element of it; subsets that filter on the cube by it) refuses the step, listed. The cube's other cells are dropped at commit and set aside with their history (the reference in memory, the Rust server streamed to compact record files under aside/ beside the model, Dec 8: built in memory, the full-size commit ran out of memory at 23.4 GB). A revert or a restore_version past the commit brings them back once the dimension is back: the user's choice for full size (Dec 8) is to load them back directly. The number cells go into the sandbox's engine as it is built, not into its writes; diff_sandbox counts them (`brought_back`) without listing them, and the commit writes their history as load files (as load_data's), which a restart replays. Text cells brought back stay ordinary writes. A model a remove has changed says format 2 in state.json, so builds from before refuse it instead of misreading it. Like add, it is read through at restart, not rewritten. Removing from a cube another model's link reads is refused, as for add. Full size (the test server, Monthly Sales losing Version, keeping Budget): remove 283 s, commit 102 s at 11.7 GB peak, restart 75 s, every check the same; the revert with the load back committed in 395 s at 20.1 GB peak (58.3M cells back; the old way ran out of memory), every value the same. **keep: sum built (Dec 8, branch restructure-sum), both engines:** each cell left is the total over the dimension, by weight, into the element a read without it looks at (so other cubes' rules leaving it out read what they read); `keep` left out means sum. Refused, listed: a dimension with no total there (a flat one), text cells, sums with more decimals than the cell's type holds unless `round: true` (half away from zero), the cube's dimension that sets cell types, writes of the sandbox's own to the cube, or an add or remove of the cube already in the sandbox. A sum of 0 makes no cell (a 0 is an empty cell). The sums are worked out from the base each time the sandbox is built (a refresh sums again); a write of the sandbox over a summed cell wins. Rules on the cube are worked out again on the sums, so a rule that is not a sum of its parts (a price times a quantity) gives other values than its total did: the answer says so. The commit sets every cell the sums came from aside (a reshape that moves no cell), and loads the sums with their history (op_id `#summed`), as the load back does; a revert or restore brings the cells back. Tests: parity with the reference call for call (refusals, a write over a sum, a copy, a refresh after the base moved, commit, revert, restores before and after), weights and rounding, and a restart after close, kill and checkpoint. Full size to measure. Replace is parked (the user, Dec 8: rare, nothing real has needed it; this design stands for when it wakes).*

## Decisions

Approved by the user (Dec 5): all five, as recommended.

1. **Defaults** as above: assume the default the read rule gives (recording it for a flat dimension), but refuse a `remove` without `keep` where the dimension has no total.
2. **Reverting a delete when the name is taken:** refused unless `rename_to` names the restored object (recommended), rather than renaming either object automatically.
3. **Other sandboxes' writes** after a restructure: kept where exact, conflicts otherwise (recommended), rather than refusing the restructure while they are open.
4. **The old form of a restructured cube** is kept on disk only (recommended, for memory), so reverting a restructure of a big cube takes as long as reading its file.
5. **Going back to version N** as one restore that commits a new version (recommended, so nothing after N is lost), rather than truncating history.
