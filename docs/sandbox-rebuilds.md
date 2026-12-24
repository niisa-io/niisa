# Sandbox rebuilds beside readers (roadmap 5b): design for approval

Roadmap: Performance, 5b. It builds on [concurrency.md](concurrency.md), step B. **Status: approved by the user on Nov 30 (E1 to E4 as recommended); 5b.1 built.**

## The problem

A structure call in a sandbox holds the whole server while it runs. Structure calls are `save_rule`, `set_metadata`, `add_cube`, `add_elements`, `rename`, the deletes, `load_dimension` in a sandbox, and the like. For as long as it runs, every read waits: the Explorer, Cell properties, other agents, and other models.

The user, Nov 29: "I thought the point of sandboxing was to work in isolation?" The user, Nov 30: "when an agent is working, nothing can read what is going on".

Measured on niisa-sales (Nov 30):
- **Live log.** One `set_metadata` changing an element's type took 26 s. A cube's default type took 21 s. A batch of three took 74 s. Readers waited for all of it.
- **Profile.** A copy of niisa-sales, one `set_metadata` in a sandbox, about 25 s (`sample`):

| Part | Time | Changes server state? |
|---|---|---|
| `replay_ops`: build the sandbox's new engine from the base and all its operations (compile, input cells, settle the rules) | 14.3 s | no (takes `&self`) |
| `feed_texts`: give the new engine the text cells its rules read, then propagate them | 11.2 s | no (works on the new engine only) |
| Install: put the new engine in place, move the sandbox's writes, text cells and spreads to it | under 0.1 s | yes |
| The tool's own checks and its answer | milliseconds | the answer only |

- **A description-only change** (`set_metadata` with `description`) took 46 s under the profiler. It rebuilds just the same, because every operation other than a subset counts as needing a new model (`needs_model`).

So almost all of the time goes on work that changes nothing the server's readers can see.

## Goal and acceptance

- While an agent's structure call runs in its sandbox, reads of the base, of other sandboxes, and of other models go on as usual. That includes the Explorer.
- Exactly the same results as today. The same code builds the same engine; only when it runs changes. The rules of [concurrency.md](concurrency.md) hold: every answer is one some serial order would give, and no reader sees part of a change.
- Writers stay one at a time, as in step B.

## 5b.1: rebuild beside readers (the freeze)

A structure tool works out its operation from the sandbox's own names. Today it does that by swapping the sandbox's meta into the `Api` (`enter`), which needs the server alone. Its rebuild needs only `&self`. So a structure call runs in three steps, all under one writer's hold, so nothing else can change in between:

1. **Plan (server alone, milliseconds).** The tool runs as today, in *plan mode*. When it reaches `restructure_ops`, the sandbox and the operations it would rebuild with are recorded, and the call stops there with an internal "deferred" result. This needs each structure tool to check first and change state only through `restructure_ops` and after it. That is not verified yet. A test checks it for each tool, and a tool that changes something earlier is fixed or keeps today's path. The hold is then downgraded to an upgradable read (`parking_lot` `downgrade_to_upgradable`): readers come back in, and other writers stay out.
2. **Build (beside readers, the 25 s).** `replay_ops` and `feed_texts` run with `&self` for the recorded operations. The result is kept for this call only, as step B keeps a load's plan. Text cells are read through the new numbering into the new engine, without moving the sandbox's own copy yet (the Nov 30 fix, now done without changing anything). A panic or an error here is kept, and step 3 runs as today, so it reports as today.
3. **Publish (server alone, under 0.1 s).** The hold is upgraded. The tool runs again, normally. `restructure_ops` finds the built engine for the same sandbox and the same operations, and installs it instead of rebuilding. If anything differs, it rebuilds as today. Nothing can differ while writers are held out, but the check costs nothing.

The tool's checks run twice, which costs milliseconds. Agents' calls take these steps (`socket.rs` `answer_for`, which a server's own stdio session uses too, so the whole test suite runs through them). The Explorer makes no sandbox structure calls.

**Not changed:** reads *of the same sandbox* still need the server alone while its meta is swapped in, so they wait for that sandbox's own call. The agent that made the call is waiting for it anyway.

**Expected:** readers wait at most the plan and publish steps (tens of milliseconds), not 20 to 70 s.

## 5b.2: cheaper rebuilds (the 25 s itself)

After 5b.1, measured again:

1. **No rebuild for descriptions alone.** Descriptions, units and the model's description change only the meta and the document. They update those in place: 46 s down to milliseconds. Anything rules or cells depend on still rebuilds: types, aliases, attributes, hierarchy, rules.
2. **Text cells before the settle.** The new engine is settled once, then the text cells are fed in and the rules settled again (the 11 s). They go in before the first settle instead, so the rules are worked out once.
3. **Later, if needed:** apply only the new operation to the sandbox's current engine, instead of replaying all its operations from the base. This is a bigger change, measured first.

## Tests

- **A read during a slow structure call answers at once**, with the value from before the call, and a write waits for the call to finish. This is the step B test with `NIISA_TEST_SLOW_PREPARE` on a structure call. It fails with 5b.1 taken out.
- **Same results.** Random scripts of structure calls, writes and reads run with the split and without it (an environment switch), comparing every answer and the final cells. The reference comparisons all stay as they are.
- **Plan mode changes nothing.** For every structure tool: after the plan step, the sandbox (operations, writes, text cells, side) and the model are byte for byte as before.
- **Gate.** Slow suite, full-size check, and S1 on the test server. Measured: one-cell reads every 20 ms during a niisa-sales `save_rule` in a sandbox, before and after.

## Decisions

| # | Question | Recommendation |
|---|---|---|
| E1 | How the tool's operation is found without the server alone: **plan mode** (above: run the tool once to the rebuild, then again to publish), or refactor every structure tool so it builds its operation from a sandbox's meta passed in (no swap, about 15 tools and 220 uses of `self.meta`) | Plan mode now. It is generic, and the tools stay as they are. The refactor would also let reads of a structure sandbox share the server, so it is a later step if those waits show up. |
| E2 | Reads of the same sandbox during its own structure call | Wait, as today. |
| E3 | Order | 5b.1 first (the freeze), measured, then 5b.2.1 and 5b.2.2 (the time), each its own PR with the test-server gate. |
| E4 | Calls over stdio | As built, the server's stdio session takes the same path as sockets, which puts every structure test through 5b.1. |

## Built (Nov 30, branch `rebuild-beside-readers`)

- `restructure_ops` is split into `rebuild` (`&self`: replay the operations, check new names, feed the text cells at the new numbers without moving the sandbox's own) and `install` (the quick rest). In plan mode (`Api::planning`) it records the rebuild (`RebuildSlot::Pending`) and stops the call with an internal Deferred result. `build_planned` makes it beside readers (`Ready`). The publish installs it when the sandbox, operations and force flag match, and otherwise rebuilds as before. A rebuild that panics is left for the publish, which reports it as before.
- These 15 tools are planned (`server.rs` `PLANNED_REBUILDS`): save_rule, set_metadata, add_elements, add_dimension, add_attribute, add_cube, rename, move_element, the four deletes, save_link, delete_link and undo_structure. save_subset, load_dimension and apply_model_document run as before: they change the sandbox other than through one rebuild, or before it.
- Switches: `NIISA_NO_PLAN=1` turns 5b.1 off. `NIISA_CHECK_PLAN=1` makes a plan pass that changed anything (version, sandboxes' operations, writes, sides, kept answers, text cells, document) panic.
- Tests: the whole fast suite with `NIISA_CHECK_PLAN=1` (2242 passed: no plan pass changed anything, and every reference comparison holds). `test_rust_socket.py` `test_reads_go_on_while_a_sandbox_rebuilds`: a read of the base during a 1.5 s rebuild answers at once, a write waits for the call, and the sandbox has the change. With `NIISA_NO_PLAN=1` the read waits, so the test sees the difference.
