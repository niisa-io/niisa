# Resource figures: memory and work time by object

Nov 26, 2026. Step 1 (memory) is built: `memory_info` (engine/src/resources.rs) and the Explorer's Resources sections and server table. Steps 2 and 3 are **(planned)**.

## Decided with the user (Nov 26)

- The Explorer shows memory and work time for servers, models, cubes and dimensions.
- Step 1 (memory) is built after the dimension load fix and the faster structure steps.
- Agents can read the figures later, through a small read-only tool.

Everything below is proposed.

## Today

- `Engine::memory_report` gives each cube's cells, cell bytes and aggregate bytes, from real allocation sizes. Only the command line prints it. It also counts empty rule cells by reading every cell, so a server cannot call it as it is.
- The Engine view times every call, waiting apart from working, with the tool and, for most calls, the model.

## What is shown

| Level | Memory | Work time | Also |
|---|---|---|---|
| Server | Total, by model, unassigned | Working and waiting by model, last hour | Log size, time to restart |
| Model | Cubes, dimensions, text, history, open sandboxes | Busy time, slowest calls, commits | Versions, open sandboxes and their age |
| Cube | Input cells, rule cells, aggregates, each open sandbox | Reads, writes, time | Fill, bytes per cell, what each aggregate saves |
| Dimension | Elements and names, hierarchies, attribute text, aliases | Last structure change and its time | Depth, widest parent, leaves no cube uses |
| Rule | Cells it makes | Time after writes | Cells per write |

The server page has a table of every object, sorted by memory or by time, so the most expensive is first. Each Overview has a Resources section.

## Rules for the numbers

- **Measured or estimated.** Cells and aggregates come from allocation sizes: measured. Dimensions, text, history and sandboxes are counted from their lengths: estimated, and marked so.
- **They add up.** What the operating system counts less what is accounted for is shown as *unassigned*, never spread over the objects. It can be large: freed memory the process keeps, and working memory.
- **Shared text is counted once.** Interned text belongs to the server; a model's figure is the text it refers to, so the models' figures may add up to more than the total. The page says so.
- **Work time, not CPU.** It is how long a call worked. A call that used four cores for a second is one second. A call over several cubes is split only where the parts are timed; the rest is *shared*.
- **Never saved,** and empty after a restart, as the Engine view's figures are.

## Costs

- Memory is worked out when asked, at most once in 10 seconds for a model, in time that grows with the number of chunks, not cells. Counts that need every cell (empty cells, unused leaves) run only when someone asks for them, and say how long they took.
- While the model's lock is per server, an answer waits its turn like any call. The target is under 5 ms of work for a model of 10 million cells; a larger one answers from the last figures and says their age.
- Timing adds under 1% to calls, measured on the swarm benchmark with it on and off. Rules are timed for each recalculation, not each cell; step 3 is dropped if that costs more.

## Agents (later)

One read-only tool, `resource_usage` (model, level, top n): the same figures, as rows, largest first, bounded like every read. It needs the same access as reading the object, once there is a security model, and so does the Explorer.

## Steps

1. **Memory:** a model's, cubes' and dimensions' figures; Resources sections; the server table. Rust only, as the reference has no such memory.
2. **Work time and calls** by model and cube, from the Engine view's timings.
3. **Rules, unused leaves,** then the agents' tool.

**Accepted when:** the figures for a generated model are within 10% of what a build with a counting allocator measures, cells and aggregates within 1%; they grow by a load's cells and fall when a sandbox is discarded; the parts and *unassigned* equal the total exactly; asking on a busy server holds no other call longer than the target; and times add up to the Engine view's. Planted bugs: an aggregate left out, a sandbox counted twice, a deleted cube still counted, waiting counted as work.

## Step 1 as built

- Measured: leaf cells and aggregates (their stores' allocation sizes). Estimated: dimensions, text, history (from a sample of 256 cells), the model document and structure history (counted once per structure change), sandboxes, spread patterns, results kept for retries, the read cache, each model's tool descriptions.
- A figure is worked out on each call unless the last took over 5 ms and is under 10 s old with the same version and sandboxes; the answer gives its age and time taken.
- The process figure is the physical footprint on macOS (it counts memory the system compressed), resident elsewhere.
- Checked against a build that counts every allocation (`cargo build --features count-alloc`, NIISA_COUNT_BIN for tests/test_resources.py): the 100k-orders copy 1.39 GB counted against 1.45 GB held (96%), gearshop 96%; small models 80 to 90% (fixed per-model costs not yet itemised). 7 of 7 planted bugs caught.
- Found on the way: the 100k-orders model's change history holds about 1 GB (about 900 bytes per attribute value written): a candidate for a compact history.

## Questions

1. Answered (Nov 26): everyone who can see the object sees *unassigned*.
