# Swarm design: rounds, proposals and the swarm screen

Draft for review, Nov 24, 2026. **(planned)**: nothing here exists yet.

## Decided with the user (Nov 24)

- A tree: a controller, about 8 function managers, about 40 area managers, up to 1,000 workers; a human gives final approval.
- Workers submit proposals; managers merge and commit. Workers do not commit.
- Drivers (FX, growth, salary rates) and structure are frozen during a round.

Everything below is proposed.

## Objects

All are durable records in the commit log's directory, so a restart loses none that was answered.

| Object | Holds |
|---|---|
| **Round** | Niisa model, org chart (models by level), budget and prices, base version, state, frozen slices, waves, limits, opened and closed by |
| **Task** | round, wave, scope (a slice), instructions, state, worker, lease end, tries, the tasks it depends on |
| **Proposal** | task, author, base version, cells written, slices read, reason, evidence, checks, state |
| **Merge** | manager, proposals taken, changes made to them, result version |

Round: `draft → open → reviewing → recommended → approved → promoted`, or `frozen` (stop switch) and `abandoned`. Task: `waiting → ready → claimed → submitted → accepted`, or back to `ready` (returned, stale, lease over) and `failed` after a set number of tries. Proposal: `submitted → checked → accepted`, or `refused`, `returned`, `stale`, `withdrawn`.

## Models by level (asked for by the user, Nov 25; defaults agreed, details proposed)

The user sets which model each level of the tree uses. Each round keeps the **org chart** it ran with:

```json
{"levels": {
   "controller":       {"model": "claude-opus-5-5"},
   "function_manager": {"model": "claude-opus-5-5"},
   "area_manager":     {"model": "claude-sonnet-5-5"},
   "worker":           {"model": "claude-haiku-5-5", "effort": "medium", "max_calls": 100, "on_failure": "claude-opus-5-5"}},
 "functions": {"sales": {"worker": {"model": "claude-opus-5-5"}}}}
```

- **Defaults:** workers Haiku 5.5, area managers Sonnet 5.5, function managers and the controller Opus 5.5 (the user's choice, Nov 25). Area managers are the first check on the workers, so Sonnet stays only if, with wrong proposals planted among good ones, it catches nearly as many as Opus (setup C).
- **Which setting wins:** the task, then the function and level, then the level. Settings left out come from the next one down; a level with no model refuses to open the round.
- **`on_failure`** (optional): after a task is returned or fails twice, its next try uses this model. Off unless set, since it can raise cost.
- **Any model:** names are free text, for any vendor or a local model. Niisa never calls a model and holds no model keys: the **runner** that starts the agents reads the setting with the round and starts each with its level's model. This keeps the engine open to any agent. Choosing models is open (decided Nov 25).
- **Changing it:** by a human, or a controller allowed to; never by a worker or manager. During a round a change applies to tasks claimed after it, and is recorded with who, when and why.
- **What was used:** the runner states the model when an agent claims a task, and the record of each proposal and merge keeps it. The server cannot verify a claim made by the runner, so it is shown as *stated*. A model other than the one set is flagged, or refused if the round says so.
- **Explorer:** the swarm screen shows the tree with each level's model; for each model, its tasks, acceptance and return rates, calls, and tokens and cost where the runner reports them. That shows whether a cheaper model is good enough for a level. Editing in the screen waits for logins; until then it is set through a tool or the round's file.
- **Agents do not see it.** A manager reviews a proposal without being told the worker's model, so the name does not colour the review.

Tests: each order of precedence; a change mid-round leaves running tasks alone; a manager or worker cannot change it; a mismatch is flagged; a restart keeps it; a round without a worker model does not open.

## Tokens and cost (asked for by the user, Nov 25; the open round budget agreed, details proposed)

Niisa never calls a model, so it cannot see tokens itself. It keeps two figures, always labelled and never added together:

- **Reported:** the runner sends `report_usage(task, model, input, cache_read, cache_write, output, op_id)` as each agent works and when it ends. Figures are running totals per attempt, so a repeat or a lost report cannot count twice. Only the runner's token may report, for its own agents; an agent cannot.
- **Estimated:** from the text Niisa sends to and receives from each connection, at about 4 characters a token. It needs no reporting, and is a lower bound: it misses thinking, prompts and the re-reading of context.

**Cost** is reported tokens by a price table the user owns: per model, with rates for input, cache reads, cache writes and output, a currency and a date. A round keeps the table it ran with. A model with no price shows tokens and no cost, and is listed. On a subscription there is no bill for each token: the cost reads *at list price, not billed*. Prices are never fetched by the engine. Money is exact decimal.

**Explorer** (swarm screen): cost of the round so far and, at the current pace, at its end; by level, function, model and agent; cost of an accepted proposal, and of work returned, failed or stale; retries on another model apart. **Coverage** is always shown ("reported for 940 of 1,000 tasks"), so missing figures never look like no cost. The Engine card may show estimated tokens before rounds exist.

**Budget (agreed Nov 25).** A round may have a budget in tokens or cost. At 80% it warns on the screen and to the controller. At 100% no new task is claimed; claimed ones may finish, so a round can end somewhat over: the screen shows the most it can still spend, where tasks have limits. Only a human raises a budget, recorded with who and why. With a cost budget, a round whose models lack prices does not open. With usage unreported for more tasks than the round allows, claims stop too, since the budget could not be trusted. The stop is as good as the reports: the runner enforces limits of its own.

**Kept** with the round's records, so a restart loses none that was answered; a closed round keeps totals by task, model and level. Cost does not reach agents below the controller, except that a claim is refused when the budget is spent.

Tests: totals equal the sum of the attempts, each counted once under repeats, reordering and a restart; a worker cannot report; nothing is claimed past the budget under many claims at once; prices changed later leave an old round's cost alone; unpriced models and missing reports are shown, never zero.

Order: the trial harness records what the CLI reports (built, not yet run with an agent); estimated tokens on the Engine card; `report_usage`, cost and budgets with rounds and the swarm screen.

## Fixed-version reads

Every read tool takes `version`: the base as it was after that commit. While a round is open its version is kept; nothing is stored per reader. Where a cell changed since, the old value is found in one shared history, not one copy per sandbox. A rule result at an old version is calculated from the inputs at that version; how stored aggregates serve old versions is the main engine question (below).

## Proposals

`submit_proposal(task, cells, reads, reason, evidence, op_id)`:

1. The caller holds the task's lease. If it has ended, the proposal is refused and the task is already with someone else.
2. Every cell is inside the task's scope and outside frozen slices, and is a valid input. A spread is resolved to leaves at submission.
3. Limits: a cell or total changed by more than the round allows is marked *needs a manager*, not refused.
4. The record is flushed to disk, then answered. The same `op_id` again returns the first answer.

Reads are recorded by the server from the calls made under the lease, at slice level, so an agent cannot leave one out. `reads` adds only what it used from elsewhere.

A proposal is *stale* when a call it made under the lease would answer differently now, leaving out what merges of its own wave changed. (Settled by the prototype: comparing slices instead would make every worker that read a group total stale at every sibling's merge, and would miss a change that reaches it through a rule.) Tasks of one wave are planned apart on purpose; the next wave reads the merged result. The prototype calls again to compare; the Rust engine will need something cheaper.

When an accepted task of an earlier wave is reopened and merged again, accepted tasks that read what changed run again, and no others.

## Claims

`claim_task(round, wave, skills)` gives the next ready task with a lease (10 minutes by default, renewed by any call under it). Scopes of open tasks in a wave may not overlap: the round refuses to open otherwise, naming the cells. So two workers can never hold the same cell.

## Merging

`merge_proposals(proposals, adjust, reason)` by a manager builds one sandbox over the base, applies the proposals in task order, runs the validation rules once, shows the combined effect on chosen totals, and commits as one version. All or nothing. A manager may not merge a proposal of its own; `adjust` is recorded as the manager's, and needs the manager above it. A refused or returned proposal carries a reason the next worker sees.

## Safety

- **Rights come from the token and the lease,** checked by the server on every call. Nothing depends on a prompt.
- **Author and approver differ** at every level; no agent principal can hold final approval.
- **Stop switch.** `freeze_round` refuses every submit and merge from the next call on. A controller or a human can use it; only a human can thaw.
- **Undo.** A merge reverts like any version, refused with a list where later merges read what it changed.
- **Limits.** Calls, open what-if sandboxes (50 for the round by default) and proposals per worker. Over the limit: refused, with when to try again.
- **Text from agents** (reasons, evidence, notes) is data. It is never shown to another agent as instructions, and Explorer escapes it.

## The swarm screen (Explorer)

Asked for by the user, Nov 24. One page per round, for a person watching or approving.

**Top: is it healthy, is it on track?** Round state, tasks done of total, time left at the current pace, agents active, waiting and silent, proposals accepted, returned and stale, tokens used where agents report them, and one **Freeze** button.

**Views**

| View | Shows | Answers |
|---|---|---|
| **Tree** | controller, functions, areas; each with progress, exceptions, age of the oldest waiting item | Where is it stuck? |
| **Map** | the plan as a grid (cost centre by account group), each square coloured by state | What is covered, what is not? |
| **Exceptions** | ranked list: over limits, failed checks, tried too often, disagreements, hostile text reported | What needs a person? |
| **Plan effect** | headline totals: last approved, this round so far, change by area, with ranges | Does the result make sense? |
| **Activity** | commits, merges, proposals, freezes, newest first, filtered by agent or slice | What just happened? |
| **Engine** | calls a second, latency, time waiting, memory, queue lengths | Is Niisa keeping up? |

**Clicking down:** area, then task, then proposal: cells before and after, what it read, its reason and evidence, its checks, its history. From any number, `explain_cell` as today.

**Approving:** once logins exist (milestone 10), approve or return, by area or whole, on the exact version shown. If it changes while the person reads, the button says so and stops. No cell entry.

**Built to stay light with 1,000 agents.** The screen never lists 1,000 rows first: it opens on totals and exceptions. The server keeps running counts, updated as things happen, so the page reads one small summary instead of scanning. It asks for changes since a sequence number every 2 seconds, through a path that does not take the model's lock, so watching cannot slow the swarm and still works while a call is running. Closing the page stops the asking.

**What exists already:** the server page lists sessions (client, calls, last tool, open sandboxes) and samples memory, CPU, calls and slow calls every 10 seconds for an hour. Missing: a session's agent, role and task; waiting time apart from working time; anything about rounds. Explorer calls also go through the hub's lock today.

**Order**

1. Engine view and sessions (useful in S3 testing, before rounds exist): waiting time, latency percentiles, read without the lock. Built (tests/test_engine_view.py). A session's agent, role and task wait for tasks.
2. Round summary, tree, activity, freeze: with the first proposals in the Rust server.
3. Map, exceptions, proposal detail, plan effect.
4. Approve and return: with milestone 10.

## Prototype (Python reference)

Built Nov 24: `niisa_ref/swarm.py`, `tests/test_swarm_prototype.py`. Not in the MCP server.

Rounds, tasks, claims, proposals, fixed-version reads by replay, merge. Small models, slow and exact: it settles behaviour and becomes the oracle for Rust.

- Every accepted proposal is in the base exactly once; every refused one has a reason.
- Nothing outside a claim can be written, by any route (cells, spreads, copies, batch).
- Random runs with workers dying, leases ending, retries, restarts and freezes end in a state a simple model predicts.

Then 1,000 scripted workers and 40 managers on the Rust server: the slowest 1% of calls under 250 ms while a manager merges; memory does not grow with waiting agents; a killed server loses no answered proposal.

## What a commit costs today (measured Nov 24)

30k model, one client, 20 cells a commit, in milliseconds (`benchmarks/2026-11-24/swarm_commit_30k.json`; the machine was also running tests, so read the shape):

| Other sandboxes open | 1 | 50 | 100 | 200 |
|---|---|---|---|---|
| holding nothing | 7 | 10 | 14 | 26 |
| holding 20 writes each | 8 | 10 | 12 | 26 |
| committing 20 behind, others holding | | 6 | 10 | 18 |
| with totals read in between | 6 | 7 | 9 | 18 |

- Cost follows the number of open sandboxes, whatever they hold. A sandbox 200 commits behind, with few others open, committed in 11 ms.
- Stack samples: the time goes to `View::project`, `View::push` and map inserts for each sandbox's delta views (`pin_overlays`), and to the disk flush. `resync_overlays` did not appear.
- Memory: 120 to 614 MB over 420 commits with 200 sandboxes open, about 6 KB per sandbox per commit.
- A 70 s commit seen once at 1,000 sandboxes is not explained by this alone. Every commit touches every sandbox's memory, and that machine was swapping, which would fit. Not tested.

So old values belong in one shared history, and nothing should be updated per reader.

## Rust: shared version history (design, Nov 24; step 1 built, #81; steps 2 and 3 built Nov 29)

**Goal.** A read of version V, and a sandbox opened at V, cost nothing to the commits that follow. Today `pin_overlays` writes each old value, and pushes each change into delta views, once per open sandbox.

**Structure.** Per cube, beside the leaf store (inputs and stored rule cells alike):

- `Undo`: a list of steps, one per commit that some pin still needs: `{version, cells: map key -> old value, deltas: one view per stored view}`. A step's deltas are the change that commit made, in each view's shape. They are built once, from work the commit does anyway when it pushes to the base views.
- `Pins`: version -> count. A round pins its version; a sandbox pins the version it opened at; a long read pins for its duration. No pin: no step is kept.

**Reading at V.** A cell: the old value in the first step after V that holds it, else the base. An additive total: the base's answer less the sum of the steps' deltas after V. A sandbox: that, plus its own cells and delta views, which hold only its own writes measured against V. Rule cells that are stored follow the same path; rules evaluated on read (ratios at totals) read their inputs at V.

**Keeping reads short.** A read must not walk hundreds of steps. Steps between two neighbouring pinned versions merge into one (the older value wins, deltas add), so a read passes at most as many steps as there are distinct pinned versions after V: one or two in a round, however many commits happen.

**What it costs.** A commit: one step, whatever the number of readers. Memory: cells changed since the oldest pin, once, plus their deltas. 1,000 workers on one round version share one pin.

**Own sandboxes.** A what-if opened on the round's version keeps its delta against V, so nothing about it changes when the base moves. Refresh re-pins to the current version and replays its writes, as now.

**Structure changes.** They build a new engine (8a.5). Old engine and its history live until its last pin goes. Structure is frozen in a round, so this is rare.

**Caches.** The cell cache's key gains the version (an epoch today). Only the base and the current round's version are cached. A view added while steps exist needs deltas for them: it is built for the base at once, and reads at older versions fall back to the leaf scan with corrections until those steps go.

**Restart.** Pins of rounds are rebuilt from the round's records by replaying the commit log back to the round's version; what-if sandboxes return from their own records (S7).

**Order, each behind parity tests against the reference and a planted-bug pass**

1. `Undo` and `Pins` with leaf cells only; totals at V by scan with corrections. A switch (`NIISA_OLD_PINS=1`) keeps the old path, so identical scripts can be compared.
2. Deltas per step; totals at V from stored views.
3. Sandboxes move to it; `pin_overlays` goes.
4. Merging of steps between pins.
5. `version` on the read tools.

**Accepted when** (30k and 1M models): commit time with 400 sandboxes open is within 20% of that with none; memory over 400 commits does not depend on how many sandboxes share a version; every existing sandbox, replay and persistence test passes unchanged; random runs of commits, opens, refreshes, reads and discards match the reference cell for cell.

**Risks.** Stets and hidden input cubes (4b.2c) store two values for a cell: both must go in the step. Text cells have their own store and need the same treatment. Links fill as commits and are ordinary steps. Float measures and HLL counts are not additive: they read inputs at V, never deltas.

**Built (Nov 29, branch vh-step2), as detailed below.** Two things found at full size and fixed: a commit of a sandbox with its own engine copied every cell it saw before applying them (it moves them again, adding old values only for cubes the base changed since), and load_data's private sandbox stayed open while the loaded cells went into the base, so each one's old value was kept in the history for nothing (it now closes first). Results: S1 at 200 agents, commit p50 636 ms to 9.5 ms, memory halved; full-size loads 942 s to 752 s; the cell check passes. At 500 agents the one lock is now the limit (step A2 onward).

**Steps 2 and 3 as they will be built (detail for approval, Nov 29).** Step 1 is built (`versions.rs`): pins, one step per run of commits between pinned versions, merging when a pin goes, leaf cells and texts. It is not used by sandboxes yet; every sandbox still takes its own copy of each change (`engine.rs` `pin_overlays`), which is about half the server's processor time at 200 agents. Building steps 2 and 3:

- **A step's delta views.** Beside its old cells, a step gets one delta view per stored view of the cube: for each cell it holds, the value at the step's version less the value at the next pinned version (for the newest step: the value now). So the base now plus the deltas of every step from V on is the base at V, view by view. A commit pushes each change once, into the newest step's delta views (the work `pin_overlays` does today for each sandbox, done once). Taking a new pin freezes the newest step. When a pin goes, its step's deltas are added into the step before it, as its cells already merge.
- **A sandbox holds its version.** The overlay is created with a pin on the current version and lets it go when dropped, committed or refreshed (refresh pins the new version and replays, as now). Its own cells and delta views hold only its writes, measured against the base at its version, so they never change when the base moves.
- **Reading in a sandbox.** A leaf cell: the sandbox's own value, else the old value in the first step from its version on that holds the cell, else the base. A total from a view: the base view, plus the delta view of each step from its version on, plus its own. A total from a leaf scan: the base, corrected by the cells of those steps, then its own. The read functions keep their arguments; they find the steps through the sandbox's version. Every place that reads `Overlay::cells` today is changed to this, and listed in the change (`leaf_get`, `overlay_set`, `delta_views`, `sum`, `leaf_cells_seen`, `empty_cells_in`, `cells_where`, the rule-view read, texts).
- **What goes.** `pin_overlays`, and the per-sandbox copies of old values. `as_of` and `read_at` (step 1's test path) become the same read with no sandbox cells.
- **What stays as now.** Commit and refresh work from the sandbox's writes, not its overlay. Sandboxes with their own model (a Side) read their own engine, whose steps work the same way. Sandboxes are not durable yet, so there is nothing new to save. Views rebuilt by adapting (`resync_overlays`) rebuild the steps' delta views too, from the steps' cells. `widen` re-keys the steps (it already does for their cells).
- **Cost of a read.** One more lookup per step from the sandbox's version on, each step holding only what changed in its interval. At 200 agents with a sandbox each, that can be up to 200 small maps for a leaf cell; measured before and after. If it matters, an index from cell to its old values by version follows, as a separate change.

**Tests before it is accepted.** Unit tests in `versions.rs` for the delta views (telescoping, merging, freezing). A random test in Rust: commits, opens, writes, refreshes, discards and adapts, every cell and every total of every sandbox compared with a sandbox rebuilt from scratch at its version (step 1's `as_of`) after each step, with a planted bug (one delta push skipped) that must fail it. The fast and slow suites unchanged. S1 on the Mac and the test server at 100, 200 and 500 agents, before and after (commit time, read time, memory), and the full-size gate on the test server before merge. Accepted as in the step plan above: commit time with 400 sandboxes open within 20% of that with none.

**Parallel reads come after,** and become simpler: a read at a pinned version touches nothing a commit rewrites except the base views, so a commit can prepare its step first and hold the exclusive lock only to apply it.

## Why calls queue, and how that ends (Nov 25)

Today one lock covers the whole server: one call at a time, over every model. A run of 1,000 scripted agents that each commit for themselves, on a 30k-cell model (Linux, 12 shared vCPUs, the slow suite also running, so rough), was stopped by us after about 9 minutes: 99.7% busy, 915 calls waiting, waits of two minutes, commits typically 360 ms (23 ms end to end with 100 agents). About 3 minutes in, commits were 92% of the time in the lock, so running everything else in parallel would have gained at most about 9%. A 20-second profile: about 54% of the processor time updating other open sandboxes (`View::push`, `View::project`, `pin_overlays`, and a map insert that is probably part of it), and up to about 10% in what looks like finding what changed since a sandbox opened (`base_changes_since`, hashing, tree lookups). 1,000 agents only reading took 1.8 ms typically, at 14% busy.

What has to be in order is the publishing of commits, and only commits should wait for it. Each step is measured before and after:

1. **Fewer commits.** Workers submit, managers merge. (Benchmark workload `merge`.) Measured on the same machine, one run each, 1,000 workers and 3 rounds (a queue in the test program stands in for submitting): 20 managers 33 s, 40 managers 30 s (typical commit 44 ms, read 3 ms, lock 39% busy, 598 MB), 84 managers 34 s (commit 331 ms, read 238 ms), 167 managers 73 s (commit 2.6 s, read 1.8 s, 1.1 GB). No commit was refused and every one of 20,000 cells was right, live and after a restart. More managers are worse for the engine. Ten managers were not measured: a write takes at most 1,000 cells, and the benchmark does not split a merge of 2,000.
2. **Version history** (above). A commit touches no other sandbox, and readers see a fixed version.
3. **`base_changes_since` made cheaper,** if a profile after step 2 still shows it. Expected to grow with the commits since a sandbox opened; not confirmed.
4. **Parallel reads** at a fixed version, on every core, during a commit too.
5. **Short commits.** A commit is prepared outside the lock, against the version it read: validation, rule results, view changes and its history step. The lock is held only to check that nothing it read or wrote has moved since, to append to the log and to publish the new version. If something moved, only what depends on it is prepared again, at most twice, then it is prepared holding the lock, so a commit cannot starve. Log flushes of commits that wait together are shared. A commit is answered only after its flush, and is visible to readers no earlier.
6. **One lock for each model.** A busy model does not hold up another. Calls over several models (`copy_to_model`, links, creating, renaming, deleting and restoring models) take the locks they need in one fixed order, by model, so two can never wait for each other; the list of models has a lock of its own, held briefly. The link loop check reads several models: it takes all of theirs, in that order.
7. **Parallel work in sandboxes** of one model: each sandbox's own cells under its own lock.

**Accepted when:** answers are the same as one call at a time, under random concurrent scripts checked against the reference in commit order; no reader sees part of a commit; a crash at any point leaves whole commits only, and none that was answered is lost; no deadlock over random calls across models (with a time limit on every wait in tests); and commits held back by one another still all finish. Planted bugs: a reader on a half-published version, a stale validation, locks taken out of order, an answer before its flush.


## Questions

1. **Old versions and stored aggregates.** Keep aggregates for the round's version beside the current ones, or correct current ones by the cells changed since? Answered above: neither; one set of corrections per commit, shared.
2. **Who makes the tasks:** the controller, from a template per function, or both?
3. **Waves:** are drivers, sales, people and costs, review enough, or should waves follow rule dependencies?
4. **Where agents report tokens,** since Niisa cannot see them.
5. **A freeze during a merge:** the merge finishes, or is dropped? Proposed: it finishes, as it is one commit.
