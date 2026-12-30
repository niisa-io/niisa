# Many agents at once

niisa is built for agents, and for many agents working on one model together: a swarm. This page is for the agent or person running one. It describes what works and how to run it well.

## Why niisa suits a swarm

Planning work splits naturally: by entity, region, product range or cost centre. A swarm can do the parts at once, but only if every agent works on the same consistent numbers and nobody's work silently overwrites anybody else's. That is what niisa gives:

- **One model, one truth.** Every agent connects to the same server and reads the same committed model. Totals, rules and FX are worked out by the engine, never by an agent.
- **Isolation.** Each agent plans in its own sandbox and sees the model as it was when the sandbox opened, so another agent's commit never moves its numbers mid-task.
- **Explicit conflicts.** Commits happen one at a time, and each catches the sandbox up with what others committed first. Where two agents changed the same cell, the committing sandbox's value wins and both values are listed, so a manager can check ([sandboxes](sandboxes.md#conflicts)).
- **Every change accounted for.** Each commit is a version: `explain_cell` says where a number came from, `diff_sandbox` what a sandbox changes, and any version can be reverted.
- **A person decides.** Agents propose and managers review; the final approval is a person's.

## Starting a swarm today

niisa never calls a model and holds no keys. Your runner starts the agents: Claude Code subagents, the OpenAI Agents SDK, LangGraph, or your own script. Each agent gets the same niisa MCP entry:

```json
{"command": "/path/to/niisa", "args": ["connect", "--start", "/home/you/.local/niisa/models"]}
```

`niisa connect --start` starts one shared server for the folder if none runs, and connects each session to it, so every agent sees the same models. (`niisa mcp-config json` prints this entry.)

Then:

1. **The controller reads the situation.** `describe_model`, then bounded reads (`read_slice` with a parent and `top`), for example Actual against Budget by entity for the closed months.
2. **It writes a brief for each worker** and gives each a slice that no other worker touches.
3. **Each worker opens its own named sandbox** (`create_sandbox` with `name`, such as `forecast-uk`), does its slice there, checks it with `diff_sandbox` and `read_slice`, and reports back with the sandbox's name. It does not commit.
4. **The manager reviews each sandbox.** Any session can read a named sandbox (with access control on, its opener and a model admin can): `diff_sandbox` and `read_cells` with `sandbox`, and `explain_cell` on the numbers that matter. It returns work with notes, or commits it with `commit_sandbox`.
5. **A person approves** the plan as a whole, for example in the Niisa Explorer (`niisa ui FOLDER --models --open`), before it is used.

### Example: the Hockey Stick forecast

The sample model (`niisa init`) has Actual through November and an empty Forecast from December to June. A swarm of four:

- **Controller** (a strong model). Reads Sales and the P&L for Actual against Budget, July to November, by entity and product. It finds the company about 11% under Budget, with two launch products far behind. It writes three briefs: *"Forecast December to June for Hockey Stick UK, in the Forecast version, bottom up by product and channel: Units and Price in Sales, opex in PnL. Start from Budget and adjust for the trend in July to November actuals; treat the launch products separately. Work in sandbox `forecast-uk`. Do not commit; report the sandbox and your assumptions."* The same for AU and US.
- **Three workers** (a fast, cheaper model), one per entity. Each seeds its open months from Budget with `copy_slice` (filtered to its entity), adjusts with `write_cells`, and checks its entity's P&L in its sandbox.
- **The manager** (the controller here) reads each sandbox's diff and the Group P&L each would give, returns one with a note if its assumptions are out of line, and commits the three in turn. They touch different entities, so there are no conflicts; the Group totals are right after the last commit.

## Running it well

From our trials of up to ten agents:

- **Levels.** A controller plans and recommends, managers review, workers do the slices. Use strong models where judgement is needed (controller, managers) and fast, cheaper ones for workers.
- **Split by slice, so writes don't overlap.** Entities, regions or product ranges. Overlapping slices are allowed, but every overlap becomes a conflict for a manager to settle.
- **Write explicit briefs.** Name the model, version, months, slice, method and sandbox. In our trials, vague briefs wasted the most work.
- **Keep reads bounded.** `read_slice` with a parent and `top`/`limit`, never whole hierarchies; a swarm multiplies every oversized read.
- **Workers don't commit; managers do,** after `diff_sandbox`. Fewer commits also means less catching up for everyone else.
- **Seed, then adjust.** `copy_slice` from Actual or Budget with a factor is one call; listing cells is hundreds.
- **Leave a trail.** Ask workers to report their assumptions with the sandbox; the manager keeps them with the commit.
- **Budget in the runner.** niisa does not see tokens: the runner should cap each agent's turns or spend, and stop the round at its budget.
- **A person has the final say.** No agent should hold final approval.

## Limits today

- **Rights stop at sandboxes, not roles.** With access control on ([who may do what](access.md)), give each agent its own token: the manager admin on the model, each worker write on its cubes, or, inside a model, element grants that give it write on its own slice and read or none elsewhere (the agent guide's *rights* topic). A sandbox is its opener's; a model admin may also read, check, commit or discard it, so the manager reviews and commits workers' sandboxes, and the commit records both. A worker with write can still commit its own sandbox: "workers don't commit" stays a rule in the brief. Without access control, any session can use any sandbox.
- **Open sandboxes come back after a restart.** A worker's open sandboxes come back on the version they stand on, however much was committed since, structure changes included; one whose model changed structure since it opened comes back refreshed onto the model as it is now, its overwrites flagged as a refresh flags them. Only one that brought back cells a remove set aside is lost.
- **Commits run one at a time.** Calls on different sandboxes run side by side; commits queue.
- **No tasks, claims or rounds in the server.** The controller hands out slices in its briefs.
