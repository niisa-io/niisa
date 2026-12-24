# Agent features: what would make agents choose Niisa

Draft for review, Nov 26, 2026. **(planned)**: nothing under *Designs* exists yet. The ranking is reasoned from the tool as it is and from agents' sessions with it. It is not researched, and no user has been asked.

## What an agent lacks

It cannot tell whether a number can be trusted, whether an action is safe, what it will cost, or what happened since it last looked. Sandboxes, validation, explanation and undo answer the second. The rest of this document is about the other three, and about doing in one call what now takes many.

## Ranked

"Where it is" was checked against the design doc, the stage 2 plan and the swarm design.

| # | Feature | Where it is | Size |
|---|---|---|---|
| 1 | **Cost before acting** (`estimate`) | Planned for rules, and for memory at milestone 9; **new** for other calls | S |
| 2 | **Model health** (`check_model`) | Parts planned (slow rules, statistical review, lineage); **new** as one call | S–M |
| 3 | **What changed** (`what_changed`) | **New.** `diff_sandbox` compares a sandbox with its base; nothing compares two versions, or explains | M |
| 4 | **Notes and assumptions** | Planned: S5, cell notes, model guide | S–M |
| 5 | **Goal seek** (`goal_seek`) | **New** | M |
| 6 | **Compare scenarios** (`try_scenarios`) | Branching planned in the planning loop; many in one call is **new** | M |
| 7 | **Checks in the model** | Planned: S4 validation rules, commit gate | M |
| 8 | **Receipts** | Planned: *Trust model and receipts* | M |
| 9 | **Forecast and backtest functions** | Accuracy measures and baselines planned (S2); functions in the engine an open question | L |
| 10 | **Odd cells** | Planned: statistical review | M |
| 11 | **Subscriptions** | Planned: events, triggers; notebook subscriptions | M |
| 12 | **Skill pack and first run** | Recipes planned in the model guide; **new** as a package | S |

So five are new, 1 only in part: 1, 2, 3, 5 and 6; 12 is new as a package. The plan has the rest; this ranking suggests an order.

**First: 1 to 4.** Small, they save calls for every agent, and the swarm needs them. **Then 5 and 6 together,** the two an agent cannot easily do elsewhere: try a hundred safe futures and show the best three, with the reasons. **Then 7 and 8** for trust, with 9 beside the forecast trial.

## Rules for all of them

- **Few tools.** Each tool costs every agent tokens in every session. A feature is an argument of an existing tool where that reads well. The first four add three (`check_model`, `what_changed`, `note`), and each needs a measured gain to stay.
- **Bounded.** Totals first, then the largest items, then how to ask for more.
- **Numbers from the engine only.** No model is called, and no text is made up: an explanation is a list of facts with cells and versions.
- **Both engines.** The reference does each one the plain way, and the Rust engine must match it. An estimate is the exception: it is checked against what was measured.

## Designs

### 1. `estimate`: the cost before acting

An `estimate: true` argument on calls that can be large: `write_cells` with a spread, `load_data`, `load_dimension`, `copy_slice`, `copy_to_model`, structure steps and `read_slice`. Nothing is written.

It answers `cells_read`, `cells_written`, `rule_cells_affected`, `elements_added`, `seconds` (a range), `memory_mb`, `response_tokens` and `blocks_others_s`: how long other calls would wait. It adds a suggestion when another way is far cheaper: *one load_data call instead of 400 write_cells*.

- Counts come from the model, at a cost that does not grow with the cells. Where that cannot be done they are a range, never a guess shown as exact.
- Seconds come from rates measured on this server since it started, so the first answers after a start have wide ranges and say so.
- `dry_run` stays: it does the work, then drops it. An estimate does not do the work.
- **Accepted when** the time falls in the stated range in 90% of benchmark calls, and an estimate takes under 10 ms on a 10M cell model.

### 2. `check_model`: what is wrong or odd here

For an agent handed a model it did not build. Findings by severity, each with where it is, why it matters and the call that fixes it.

| Finding | Severity |
|---|---|
| Rule that fails, overflows or never applies to a cell | Error |
| Link whose source is missing, or not refreshed since the source changed | Error |
| Element in no cube's data and no rule; cube with no data | Note |
| Leaf outside every hierarchy, so it is in no total | Warning |
| Total with one child; hierarchies that give different totals over the same leaves | Note, Warning |
| Element, cube or rule with no description; measure with no unit | Note |
| Likely duplicates: names that differ by spacing, case or a small spelling change | Warning |
| Version or month gaps: a month with no data between months with some | Warning |
| Slow rules, by the resource figures | Note |

- Arguments: `cube`, `severity`, `limit`. Checks that need every cell run when asked for (`deep: true`), and say how long they took.
- A finding can be accepted with a reason, and is then counted, not listed. It is kept as a note (4).
- **Accepted when** a model with one planted fault of each kind gives each finding once, and the example models give none that a reviewer calls wrong.

### 3. `what_changed`: since a version, and why

`what_changed(since, until?, cube?, slice?, limit)`. `since` is a version, a time, or `"last_seen"`: the last version this session read, or this principal read once there are principals.

Answers, in order:

1. **Headline:** commits, sandboxes, loads, agents; cells changed by cube; structure and rule changes in words.
2. **What moved most:** totals, largest change first, with value before and after.
3. **Why:** for each, the leaves and rules that explain most of it, down the hierarchy until 80% is accounted for, with the rest given as *other*. A rule whose text changed is named apart from its inputs.
4. **Who:** the commits behind each, with their messages.

- It needs old versions: version history step 1 reads them (branch `version-history`, not merged). What is no longer kept answers with the oldest version it can use.
- Contributions are exact for sums. For products (price times volume) the parts are given with the mixed part on its own, not shared out by a hidden choice.
- **Accepted when** the parts add up to the change exactly, on random models and commits, in both engines; and an agent answers "why did margin fall since May?" in at most two calls.

### 4. Notes and assumptions

Brings S5's notes forward, without tasks: an assumption, question, finding, handoff or lesson, on a cell, slice, rule, element or cube.

- Fields: type, text (4 KB), author, time, version, status, `review_by`, evidence (cells and versions).
- Written with one tool, `note` (add, answer, close); **read where they matter**: `explain_cell`, `read_slice` and `describe_model` say how many there are, newest first, and return them on request. `what_changed` lists new ones.
- **Stale when** the numbers under one change, or its date passes: marked, not removed.
- In a sandbox until commit, in history after it. They never take part in calculation.
- Served as untrusted data from their author, never as instructions, capped in length and number, and never in an error or a tool's description. A note is a way to inject a prompt, so this is tested: a note that gives orders comes back quoted, with its author.
- Author names are only as good as the sign-in. Until principals exist, a note says which client wrote it, unverified.
- **Accepted when** notes survive a restart, a revert and a rename of what they are on; a note on a deleted element is kept and found; and no note changes a number.

## Then: goal seek and scenarios, in outline

- **`goal_seek(target cell, value, levers, limits)`:** finds the lever values that reach the target, in a sandbox. For one lever with a one-way response, by bisection; for several, least change from today, when the response is close to linear. It answers the levers, what is reached, what stopped it, and *not reachable within these limits* when that is so. Never approximate without saying so.
- **`try_scenarios(list of changes, outputs, rank by)`:** applies each to its own sandbox, reads the outputs, ranks them, keeps the ones asked for and drops the rest. One version for all, so they compare. Bounded by the cost from `estimate`.
- Together: goal seek inside each scenario. Both depend on version history step 2, so that many sandboxes are cheap.

## How to tell whether they help

The trial harness gives the same planning task to agents with a feature and without it, several times each, and compares accuracy, calls, tokens and time. A feature that does not help is removed. It uses the plan's allowance, so it runs when the user says so. Until then, recorded sessions show how many calls each feature would have replaced.

## Not proposed

A chat window; questions in plain language inside the engine (the agent does that); a tool for each report; any call to a language model; reputation scores that give rights.

## Questions

1. Is `last_seen` by session enough until principals exist?
2. May a check's accepted finding stay accepted when the model changes under it? Proposed: no, it comes back.
3. Answered (the user, Nov 26): notes come before identity (S4), their author marked unverified until there are principals.
4. Does forecasting go in the engine (9), or stay with the agents and only be measured? An open question in the design doc.

## Order

1. `check_model` (structure findings) and the skill pack. 2. `estimate`. 3. Version history merged, then `what_changed`. 4. Notes. 5. Goal seek and scenarios, after version history step 2. After the import work, and with the resource figures' step 1, which `estimate` and slow rules read.
