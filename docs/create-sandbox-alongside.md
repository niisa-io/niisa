# Opening a sandbox alongside everything else

**Design, for the user's approval (Dec 2).** Roadmap Order item 0.7 (sandboxes off the server lock), the part after #167 (part 1, sandbox writes side by side) and 1b (diff and validate side by side). It replaces part 1c (sandboxes made ready in advance), which was measured and rejected.

## The problem, measured

The agent-pace swarm on the test server (full size, 50 readers, 50 writers; `NIISA_TIMES` gives each call's queue, lock wait and work, Dec 2):

| p50 / p99, seconds | queue for a call thread | lock wait | work | end to end |
|---|---|---|---|---|
| `write_cells` (sandbox write) | 4.15 / 6.69 | 0.15 / 1.43 | 0.40 / 1.47 | 5.00 / 7.71 |
| `create_sandbox` | 1.55 / 6.13 | 1.13 / 9.27 | 0.13 / 1.29 | 3.34 / 13.85 |
| `read_cells` | 0.00 / 5.69 | 0.11 / 1.13 | 0.00 / 0.46 | 0.40 / 6.16 |

- `create_sandbox` takes the model alone, so it waits for every call holding it, and new readers wait behind it (the lock lets a waiting writer in first).
- The server runs calls on a fixed pool of call threads (12 on the test server). A `create_sandbox` waiting for the lock keeps its thread; when the writers open sandboxes in a burst at a round's start they fill the pool, and every other call queues for a thread. While calls queued, the threads were mostly held by `create_sandbox` calls waiting for the lock.
- Proof (same swarm, `NIISA_CALL_THREADS=100`, no code change): the thread queue went to 0; sandbox writes p50 4.65 to 0.27 s and 5.41 to 0.97 s, p99 7.2 to 1.2 s and 8.0 to 1.9 s; reads p99 5.8 to 1.3 s. But `create_sandbox` went from 3.5 to 8.4 s p50 (21.9 s p99) and commits from 1.3 to 2.7 s: the 50 creates then all wait for the lock at once, one behind the other. More threads move the wait; they do not remove it (and the small pool is there to keep memory down, Nov 28).

## What opening a plain sandbox changes

A plain `create_sandbox` (no `from_sandbox`, no `revert_version`) changes four things, all small (write.rs `create_sandbox`, part 1b):

1. the next sandbox number (`Api::next`), and every 1,000 numbers one line in the commit log reserving the next block (`Persist::reserve`);
2. an empty overlay in the engine's overlay map (`Engine::overlays`) and its text store entry (`TextStore::overlays`);
3. a pin on the current version (`Versions::pin`) and, for a version not pinned yet, an empty step (`Engine::steps`);
4. the sandbox in the model's list (`Api::sandboxes`).

None of these needs the model alone, except that today they live in plain maps and vectors that only `&mut` code can grow.

## The design

A plain `create_sandbox` runs with the model held shared, like a sandbox write:

- **Number:** `next` becomes an atomic; the block reservation takes a small lock around the log append (once per 1,000).
- **New sandboxes wait in a small list of their own until the model is next held alone.** `Api::fresh` (a mutex around a list of `Arc<Sandbox>` with their overlay and text entry) takes the new sandbox. Every call that takes the model alone first moves the fresh ones into the real list and maps (`absorb_fresh`), so code holding the model alone sees one ordinary list, as today: the 267 uses of `sandboxes` do not change.
- **Lookups on the shared path** (the calls that already run side by side: reads, sandbox writes, diff, validate, `can_share`) find a sandbox in the list or among the fresh ones through one function (`Api::find_sandbox`), and an overlay in the map or among the fresh ones (`Engine::overlay`).
- **The pin waits too.** The fresh overlay reads the base at the version it opened at. The base changes only with the model held alone, and that first absorbs the fresh sandboxes, pinning their version and making its step, before anything changes. So a fresh sandbox's version is always the current one while it is fresh.
- `from_sandbox`, `revert_version`, a model being loaded, and a sandbox with structure changes keep taking the model alone, as now.

## Accuracy

- The existing concurrency tests (`test_rust_sandbox_concurrency.py`: random scripts run at once against the same scripts one after another, writes and commits at once, the live plain check after each run), plus opens in the mix.
- New: a sandbox opened while a commit waits sees the base as at its open, not the commit; numbers stay consecutive and unique across a restart (the reservation); a fresh sandbox listed by `describe_model`, the Explorer's open sandboxes and `activity`.
- Planted bugs: absorbing without pinning (the sandbox would see a later commit); two creates taking the same number. Both must fail the tests.

## Effect, and the measurement that decides it

Expected on the same swarm: `create_sandbox` p50 from 3.5 s to under 0.5 s; sandbox writes and reads at least the 100-thread results above (no thread queue) without the rise in commits. It is merged only if the swarm shows that beyond the run-to-run spread (about 1 s at p99, 0.1 to 0.8 s at p50).

## Unknown, measured first

`create_sandbox`'s own work is 0.13 s p50 (1.29 s p99), more than four small changes should cost. A likely part: an empty overlay copies each view's element map (`View::empty_like`, `map: self.map.clone()`), per view per cube, and so does an empty step. Step 1 of the build times it; if it is most of the 0.13 s, the maps are shared (`Arc`) instead of copied, as part of this work.

## Depends on

#167 (part 1) and 1b: this builds on their shared path. #167's read regression (read p99 8.6 to 13.1 s, measured with the swarm's reads that were then failed calls) is to be measured again with the corrected swarm before it is merged.

## Build steps

1. Time `create_sandbox`'s work by part (the overlay, the step, the list).
2. Number, fresh list, `absorb_fresh`, `find_sandbox`, `Engine::overlay`; the routing in `Server::can_share`.
3. Tests and planted bugs; the full slow suite on the test server.
4. The swarm against today's (`timesp2`) and the 100-thread run (`timesp3threads`).
