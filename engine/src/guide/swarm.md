# Several agents on one model

Planning splits naturally by entity, region, product range or cost centre. niisa lets many agents do the parts at once on one model: each works in its own sandbox on the same consistent numbers, commits happen one at a time, and every change is kept with who made it.

## Roles

- **Controller** (a strong model): reads the situation, splits the work, writes the briefs, and recommends. It does not give final approval: a person does.
- **Managers** (strong models): review workers' sandboxes and commit them, or return them with notes. In a small swarm the controller is also the manager.
- **Workers** (fast, cheaper models): each does one slice in its own sandbox and reports back. Workers do not commit.

## Running a round

1. **Read first.** The controller calls `describe_model` and bounded reads (`read_slice` with a parent and `top`): Actual against Budget by entity for the closed months, say.
2. **Split by slice so writes do not overlap.** One entity, region or product range per worker. Overlap is allowed, but every overlapping cell becomes a conflict for the manager.
3. **Write an explicit brief for each worker.** Name the model, version, months, slice, method, the sandbox name to use, and what to report. Vague briefs waste the most work. For example: *"In model Hockey Stick, forecast Dec-25 to Jun-26 for entity UK in version Forecast, bottom up by product and channel (Units and Price in Sales, opex in PnL). Seed from Budget with copy_slice, then adjust for the July to November trend. Work in sandbox forecast-uk. Do not commit. Report the sandbox name, the UK totals by quarter, and your assumptions."*
4. **Workers work in their own named sandbox.** Seed with `copy_slice` (one call) rather than writing cell by cell; adjust with `write_cells`; check with `diff_sandbox` and `read_slice`; write assumptions into text cells if the model has a comment measure.
5. **The manager reviews.** `diff_sandbox` (with `cube` and `cells` to see the effect on, say, Group EBIT), `read_cells` with `sandbox`, `explain_cell` on the numbers that matter. Then `commit_sandbox`, or return the work with notes.
6. **A person approves** the result, in the Explorer or from the manager's summary.

Commits run one at a time, and each catches the sandbox up with what others committed first. Where two sandboxes changed the same cell, the committing one wins and both values are listed in its answer, so the manager can check.

## Identity and rights

On a server with access control (an access store in its models folder), give every agent its **own principal and token**: the commit record, Activity and `explain_cell`'s history then say which agent made each change.

- **Manager:** admin on the model. A model admin may read, diff, explain, validate, commit and discard any sandbox in the model, but only a sandbox's opener writes into it.
- **Worker:** write on the cubes of its slice, read on the rest. A worker with write can commit its own sandbox, so "workers do not commit" stays in the brief.
- Inside a model, a model admin limits each worker to its slice with grants on elements (write on its region, read or none elsewhere) and locks data with rights rules; see the guide topic rights.
- A server admin makes principals and tokens with the access tools (`create_principal`, `grant`, `create_token`) or `niisa principal`, `niisa grant` and `niisa token create`. Scope a token to the models it needs, and to `read` for an agent that only reports.

Without access control, every session may do everything, and each agent should still use its own named sandbox.

## Keep it cheap

- Bounded reads: a swarm multiplies every oversized read by its number of agents.
- Fewer commits: each commit puts every other open sandbox one version behind.
- niisa does not see the agents' tokens or spend: the runner should cap each agent's turns or cost.
- Open sandboxes come back after a restart on the version they stand on, their own structure changes too. One whose model changed structure since it opened comes back refreshed, as `refresh_sandbox` does: check `diff_sandbox` before committing it.
