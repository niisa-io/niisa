# Incremental link updates: design for approval

Status: **built** (Nov 29, approved by the user). Gate: full-size swarm 26 to 439 commits, median read wait 69 to 2.3 s; all 5 link cubes equal to a full fill; slow suite with verify mode passed. Built as designed, with two changes: link reads run beside readers (only the pin and the cell writes take the hub alone), and only the changed link cells are written. Verify mode found that attribute texts no rule reads were not in the version history; the text store now marks each change.

## Why

The full-size swarm benchmark (10 readers and 10 writers, one cell per commit) did 26 commits and 67 reads in 10 minutes. A read waited 69 s at the median.

The profile shows the commit itself takes 0.06 s (0.6 s with the OPEX rule). After every commit, the link **Sales by CC** reads all 4.17M rows of its source again and writes them into finance. That took about 25 s:
- finding the cells: 6 s;
- summing them: 8 s;
- building the rows: 6 s;
- other: 2.6 s;
- writing into finance: 2.5 s.

Two fixes in PR "link fill speed" bring that down without changing what is computed:
- An empty commit no longer refills (25 s to 0.07 s).
- The rows are built on every core (6.2 s to 1.0 s).

A one-cell commit still costs about 21 s of refill, because a full read scales with the source cube, not with the change. Only an update that touches what changed scales with the swarm.

## How

Revive the parked branch `link-incremental` (Nov 28, about 460 lines) onto current main:

1. **A cache per link.** For each link, the source keeps one entry per combination of the mapped elements: how many cells it has and their weighted sum, at full precision, never rounded. It also keeps the version it was read at. With version history (#125), keeping that version is cheap: no copies per commit.
2. **An update from what changed.** The next fill takes the source cube's cells changed since that version, from the version history. It adds each one's difference (new minus old, times its weights) to its combination's sum. Then it works out again only the combinations that moved, and rounds each to the link cube's type when it writes it.
3. **Exact by construction.** Values are scaled whole numbers, so adding differences gives exactly the sum a full read would. There is no drift.
4. **Falls back to a full read** when an update cannot be exact or cheap:
   - a structure change in the source (a rebuilt engine);
   - the link itself changed;
   - a text change in an attribute the link maps by;
   - more than four mapped dimensions;
   - combinations a sum does not give (cells a rule calculates at total level);
   - more changed cells than a full read would cost. Each cache times its full read and its updates, and picks the cheaper.

## Accuracy guards

- `NIISA_LINK_VERIFY=1` compares every cached update with a full read and stops the server on any difference. The fast suite and the slow suite run with it on.
- A random test commits random changes, including weights, rules, attributes, structure and reverts, and compares the link cube with a full refill after every commit.
- The gate before merging: the full-size build and its 242 checks, plus a cell-by-cell comparison of every link cube against a full refill at the end of the build and after the swarm benchmark.

## Costs and risks

- **Memory:** about 40 bytes per combination. Sales by CC has 4.17M combinations, so roughly 170 MB, kept while the link exists. A cache could be dropped under memory pressure (and the link read in full next time). The measured figure comes with the build.
- **Code:** about 460 lines, most of them in `links.rs` and `engine.rs`. The update path runs beside the full read, which stays for every fallback and for restarts.
- **Risk:** a missed dependency would leave a link stale. The fallbacks name every case that is not a sum of the source's stored leaves, and verify mode checks the rest on every update in the test suites.

## Expected gain

A one-cell commit's refill should drop from about 21 s to milliseconds. This will be measured on the full-size swarm benchmark (10+10 agents, 10 minutes) against today's 26 commits and 69 s median reads.

## Decision for the user

Build it as above, with the guards and the gate? The alternative is to keep full refills and accept seconds per commit at full size.
