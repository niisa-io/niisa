# Concurrency design (Nov 28): approved

Roadmap: Performance, **Concurrency**, and Swarms, "Concurrency: ending one call at a time" (steps 4 to 6).
Builds on [swarm-design.md](swarm-design.md), "Why calls queue". **Approved by the user on Nov 28: D1 to D5 as recommended.** Before step A is built, `swarm_s1.py` is run again on current main, to see whether agents now wait mostly on reads or on commits.

## Today

- One `Mutex<Hub>` covers the whole server (`socket.rs`, `ui.rs`, through `sessions::hold`). Every call, from every agent and from the Explorer, over every model, runs one at a time.
- After every call, `Hub::fill_links` refills stale link cubes, still holding that lock.
- At full size, one forecast load holds the lock for about 68 s: check 1.5 s, planning 19 s, apply 15.7 s, history and log 4 s, links 27 s. For that whole time, every read waits, even one-cell reads of another model and the Explorer's.
- What the code already allows:
  - Every read tool takes `&self` (`read_slice`, `read_cells`, `describe_model`, `explain_cell`, `search_elements`, `drill_through`, `export`, `list_functions`).
  - A compile check shows `Hub`, `Api`, `Engine` and `Meta` are `Send + Sync`. Their caches already sit behind their own small locks or atomics.
  - So shared read access is possible without reworking the engine.
- What it does not allow yet: reads *during* a write. The base is one mutable copy. Version history (`versions.rs`) keeps old *input* values for sandboxes. It does not keep totals or rule results at an old version.

## Goal and acceptance

Accuracy comes first. Every answer must be one that some serial order of the same calls would give.

The acceptance criteria are unchanged from swarm-design.md:
- Random concurrent scripts give the same answers as the reference run in commit order.
- No reader sees part of a commit.
- A crash leaves whole commits only, and no answered commit is lost.
- No deadlock over random calls across models: every wait in tests has a time limit.
- Planted bugs are caught: a reader on a half-published version, locks taken out of order, an answer before its flush.

Measured before and after each step:
- `benchmarks/swarm_s1.py` (30k cells, 100 and 1,000 agents).
- On the test server at full size: one-cell reads and Explorer calls while a forecast load runs.

## The design, in four steps (each its own PR, measured, then the next)

### Step A: one lock per model; reads share it

- Each model gets its own `RwLock` (`parking_lot`, see D1). The list of models gets a lock of its own, held only to look a model up, add one or remove one.
- Read tools take the model's lock **shared**, so many reads run at once on every core. The Explorer's reads do too.
- Write tools take it **exclusive**. This covers sandbox writes, commits, loads and structure calls.
- A busy model no longer holds up another.
- Calls over several models take their locks in **one fixed order, by model id**, so two calls can never wait for each other. These are `copy_to_model`, link fills, the link loop check, and create, rename, delete and restore of models.
- Link fills:
  - The source model is locked shared (`fill_rows`) and the reading model exclusive (`fill_link`), in model-id order.
  - The `filled` and `fill_gen` bookkeeping moves under a small lock of its own.
  - A load into Sales then blocks Finance only while Finance's link cube is written, not while Sales is loaded.
- Server-wide statistics (`sessions.rs` `RUNNING`) become one entry per running call, as several calls now run at once.
- Answers do not change: a read holds its lock for the whole call, so it sees one committed version, as today.

**Expected:** reads in parallel, and work on one model never waits for another. Reads of the *same* model still wait for that model's writes.

**Built in two parts.**
- **A1** (Nov 29, PR #124, branch `shared-reads`): one `parking_lot::RwLock` over the hub, so reads share it.
  - These tools take it shared: `describe_model`, `search_elements`, `read_slice`, `read_cells`, `explain_cell`, `drill_through`, `list_functions` and `activity`, plus initialize, ping and tools/list.
  - They do so in the base, or in a sandbox without structure changes of its own. A sandbox with structure changes swaps its meta in while it runs (`Api::enter`), so its reads take the hub alone.
  - The Explorer's reads share the hub too. `IN_CALL` is shared, so a stop signal waits for every call in flight.
  - The Engine view lists each running call (`running_calls`); its busy figure can pass 100%.
  - The call log writes whole records one at a time.
  - The stdio server takes the same split, so the whole suite runs through the shared reads.
- **A2:** a lock per model.
- **Before A, the call pool** (PR #122): calls run on a fixed pool of call threads, one per core, instead of on each agent's connection thread. That holds mimalloc's per-thread memory to the cores, not the number of agents.

### Step B: writes prepare beside readers; only publishing is exclusive

- A write takes the model's lock as an **upgradable read** (`parking_lot`). That holds out other writers but lets reads go on. Under it the write does the expensive part:
  - `load_data`: parse, check rows, planning (old values, sums, compare). That is about 21 s of the full-size load.
  - `commit_sandbox`: validation, rule results, the change set.
  - Link fills: reading the source rows.
- It then upgrades to **exclusive** only to apply the change set to the store and views, append to the log and flush it, and publish the new version. For the full-size load that is about 20 s, down from about 68 s.
- Nothing can move between preparing and publishing, because writers are still one at a time per model. So there is no "check that what I read has not moved", and no preparing again. Results are exactly those of today's code path, split in two.
- A commit is answered only after its flush, and readers see it no earlier, as today.

**Expected:** reads of a model wait only for the publish step of its writes, not the preparation.

**Built (Nov 30, branch `step-b`), on the one hub lock (A2 later).**
- A write call takes the hub as an upgradable read, prepares, upgrades to publish, then lets readers back in for its link fills (`socket.rs` `answer_for`; `sessions.rs` `hold_upgradable`, `upgrade`, `downgrade`).
- `load_data` plans beside readers: rows read and checked, sums, each changed cell's old and new value, the answer so far (`load_plan`, taking `&self`). The plan is kept for that one call, keyed by its arguments, and cleared after it; publishing (`load_publish`) applies it, writes the history files and the log, and flushes. Without a plan (the Explorer, a plan that panicked), `load_data` plans as before.
- Link fills read their source rows beside readers and take the hub alone only to write each link's cells, one link at a time in link order (`hub.rs` `fill_links_in`, the same loop for every caller). A reader can now see a write published before the link fills that follow it: each fill reads as a step of its own, serially after the write, and the writer's answer still comes after its fills.
- `commit_sandbox` is not split. A profile of S1 (Mac, 300 agents) shows its time in rule recomputation (`propagate`) and the log flush, both publishing; validation, which could move, does not show (agents' sandboxes are validated already). Splitting it would need `validate_sandbox` to take `&self` for no measured gain.
- Measured (Mac, `benchmarks/reads_during_load.py`, a 3M-row load into the 30k model, one-cell reads every 20 ms): before, 2 reads during the 6.5 s load, one waiting 6.5 s; with step B, 86 reads, p50 0.2 ms, the longest 2.5 s (the publish).
- Gate (test server, Nov 30): a 10M-row load (19 s): before, 2 reads, one waiting 19.8 s; with step B, 477 reads, p50 0.7 ms, p95 1.0 ms, one read waiting 9.2 s (the publish, 5M cells). Full-size check 242/242, loads 642 s (main 618 s, within run-to-run spread). S1 unchanged (200 agents: commit p50 8.8 ms; 500: commit 1.1 s, publishing-bound). Slow suite 2235 passed.
- Tests: a read during a load's planning answers at once with the value from before it, and a write waits for the load (`test_rust_socket.py`); a read during a link fill answers at once, sees the write but not yet the fill (`test_rust_step_b.py`). Both fail with step B taken out.

**Batches over a socket run call by call (Nov 30).** A batch used to hold the hub for all its calls: Claude Desktop's batch of 11 save_rule calls held niisa-sales for 3.6 minutes, and the Explorer and other sessions waited the whole time. Now each call takes the hub only for itself, as if sent on its own (`socket.rs` `answer_batch`, `server.rs` `run_batch`), so readers and other agents get in between. The answer is the one the whole batch gives (the same code builds it), and a batch still stops at its first refused call. Calls of other sessions can now run between a batch's calls, as they could between separate calls. Over stdio a batch runs whole, as before. Between its calls, a batch waits until the calls already waiting for the hub have taken it (at most 200 ms; `sessions.rs` `let_waiting_in`): without that, a write letting readers back in woke them, but the batch's next call could take the hub alone again before they ran, and under load a reader waited for the whole batch. Tests: a read during a batch of three 1.5 s writes answers at once, and the answer equals the stdio one; a refused call stops the batch the same way (`test_rust_socket.py`).

### Step C: measure, then decide on reads during publishing

After A and B, measure how long publishing holds readers out. This covers S1 commits, full-size loads, and the OPEX rule commit. Then pick one of:

1. **Leave it.** Publish steps are short enough.
2. **Publish in chunks at a fixed version.** Readers pin the version before the commit and read through version history between chunks. That needs version history for totals and rule results (one set of corrections per commit, shared, as swarm-design.md question 1 proposes). This is the hard part, and it is only worth building if C measures the need.

### Step D (later, only if S1 shows writers queueing): optimistic writers

Several writers on one model prepare at once against the version they read. On publish, each checks that nothing it read or wrote has moved. If something has, it prepares again, at most twice, then once more holding the lock, so it cannot starve. This is swarm-design.md step 5 in full. Step B is its safe first half.

Swarm-design step 7 (parallel work in different sandboxes of one model) also comes after these steps.

### Step E (roadmap Order item 0.7): sandboxes off the server lock

**Why.** The agent-pace baseline (Dec 1, full size, 50 readers and 50 writers): read waits median 3.6 s, p99 12.2 s; 80% of reads waited over a second; a sandbox write's median was 7 s. Every sandbox write holds the whole server while it works out its rules, although it changes nothing but its own sandbox. Commit by fold (item 5) shortens commits; this step is the rest.

**What a sandbox write changes today** (engine.rs `write_batch_in`, `propagate`; write.rs `apply`):
- its own overlay (taken out of `Engine::overlays` and put back);
- two per-call fields of the engine: `total_memo` (a batch's totals cache) and `overflow` (why a result was too large);
- its own records in the API: `Sandbox` (writes, operations, spread patterns) and its cells in the text store's overlay.

It reads the base only at its pinned version (version history steps 2 and 3, #125), so a write elsewhere cannot change what it sees.

**The change.**
1. Each sandbox gets its own lock: its overlay, its `Sandbox` record and its text overlay move into one `Arc<Mutex<SandboxState>>`. The engine keeps a registry of them behind a small lock of its own.
2. `total_memo` and `overflow` become per-call values, passed along or returned, not engine fields. Propagation in a sandbox takes `&Engine` and `&mut Overlay`.
3. Sandbox calls (`write_cells`, `copy_slice`, reads in a sandbox, `diff_sandbox`, `validate_sandbox`) take the model's lock **shared** and the sandbox's own lock. Many sandboxes then work at once on every core, beside readers of the base.
4. Calls that change the base or the set of sandboxes take the model's lock **exclusive**: commits (by fold), discards, create_sandbox (it pins a version), refresh, loads, structure publishes, checkpoints. A commit waits for the sandbox calls in flight; a sandbox call waits for a commit to publish.
5. The model's lock becomes one lock per model (A2), as part of this step.

**Part 2 (after part 1 is measured):** sandboxes with structure changes of their own (`side` engines, 5b) under the same per-sandbox lock; today they already rebuild beside readers and publish alone.

**Accuracy.**
- Answers stay ones some serial order gives: a sandbox call sees the base at its pinned version and its own sandbox, both fixed while it runs.
- Tests: random concurrent scripts against a serial replay; torn reads; lock order; **the plain check's live audit (item 6) after every concurrent run**, so a wrong number anywhere fails the test.
- Planted bugs: a sandbox reading the live base instead of its version; two calls in one sandbox at once without its lock.

**As built (part 1, PR #167, Dec 2).** Close to the plan, with the locks split by what they hold rather than one `SandboxState`:
- `Engine::overlays`: each overlay behind its own lock. Propagation in a sandbox takes `&Engine`, keeps its batch totals cache in the overlay, and returns why it refused (`Refused`, with the overflow) instead of setting an engine field.
- `Sandbox::work`: writes, op answers, validation mark and spread patterns. `TextStore`: a lock per sandbox overlay. Code holding the model exclusively uses `get_mut` and takes no lock.
- `Sandbox::call` (E1, a `Mutex`): calls on one sandbox on the shared path take turns, so a write plans from the sandbox as it is and a read never sees a write half applied.
- Lock order: the server (shared), the sandbox's call lock, its `work`, then its overlay or text; no lock is taken twice.
- `write_cells` and `copy_slice` with a sandbox that has no `side` go to `Server::can_share` (`SHARED_WRITES`); `NIISA_SANDBOX_WRITES_ALONE=1` takes them alone, as before. Without a sandbox (a direct write commits) they stay exclusive.
- **The work budget is per call:** each call thread keeps its own deadline, and work handed to rayon checks a `budget::Handle` taken before. It was one deadline for the process, safe only while writers never overlapped.
- **Crash-only:** a panic in a shared sandbox write marks the model (`Server::broken_shared`), and the hub reopens it alone before the answer goes back.
- Tests (`test_rust_sandbox_concurrency.py`): slow writes into four sandboxes finish together; six random scripts run at once end where the same scripts run one after another do, with the base unmoved; two clients adding to one cell of one sandbox lose nothing (the planted bug, the call lock taken out, loses 30 of 60); a panic over a socket reopens the model.
- Still to do: `diff_sandbox` and `validate_sandbox` on the shared path; A2; the plain check's live audit after the concurrent tests (item 6); the planted live-base bug.

**Measured:** the agent-pace swarm at full size, against the fold run (item 5): read and write waits, p50 and p99.

**Decisions (approved by the user on Dec 1, as recommended: E1 a `Mutex`, E2 part 2, E3 commit first).**

| # | Question | Recommendation |
|---|---|---|
| E1 | One lock per sandbox: a `Mutex` (calls in one sandbox one at a time), or a read-write lock (reads in one sandbox together) | `Mutex`: an agent calls its own sandbox one call at a time anyway; simpler |
| E2 | Sandboxes with structure changes (side engines): in part 1, or part 2 after measuring | Part 2 |
| E3 | A commit waits for sandbox calls in flight (each limited by the work budget, 300 s), or sandbox calls are made to wait as soon as a commit is waiting | A waiting commit stops new sandbox calls from starting (the `parking_lot` writers-first default, as D4): a commit waits at most for the calls already running |

## Decisions (approved Nov 28, as recommended)

| # | Question | Recommendation |
|---|---|---|
| D1 | Lock library: `parking_lot` (adds a dependency; gives upgradable reads and fair queueing) or std `RwLock` (no upgradable reads, so step B would need its own writer lock beside it) | `parking_lot` |
| D2 | Writers on one model: one at a time (steps A and B), or optimistic parallel writers now (step D) | One at a time now; step D only if S1 shows writer queueing |
| D3 | Reads during a publish: wait for it, or read at a fixed version through version history (step C.2) | Wait for now; decide after measuring step C |
| D4 | Fairness: a waiting writer stops new readers from starting (writers cannot starve; a read waits at most one publish), or reads always go first | Writers first (the `parking_lot` default) |
| D5 | Order: A, then B, each with its own PR, comparison tests and test-server gate | Yes |

## Tests (with step A, extended in B)

- **Random concurrent scripts.** Several threads run random calls over two or three models: reads, sandbox writes, commits, loads, links and structure. Each answer is checked against a serial replay in the commit order the log records.
- **Torn reads.** A reader sums a total while a writer moves value between two leaves in one commit. The total must never change.
- **Lock order.** A debug build asserts that model locks are taken in increasing id order. Planted reversed order must be caught.
- **Flush before answer.** A crash injected between the flush and the answer, and between apply and the flush. After restart, every commit that was answered is present.
- **Wait time limits** in every test, so a deadlock fails the test rather than hanging it.

## Out of scope here

- Durable sandboxes, read tracking (S3, swarm-design step 8) and checkpoints that pause writers (roadmap: incremental copy-on-write checkpoints). Checkpoints keep their current behaviour: they take the model exclusive.
