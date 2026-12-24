# Activity: who changed what, by model, cube and dimension

Nov 26, 2026. Design, reviewed (see "Review" at the end), then built on branch `activity`.

## What it is, and what it is not

- **Activity** is an object's change history: each commit that changed it, when, by whom, through which tool and sandbox, and what changed. The Explorer shows it on a model, a cube and a dimension.
- The **Logs** tab (server page) is the server's own record: starts, safe mode, models not opened, refused and slow calls. Logs are kept to a size and cover the whole server. Activity covers one model, and it lasts as long as the model's history.

## What niisa keeps today

| Kept | Where | Survives restart |
|---|---|---|
| Every committed input cell: version, sandbox id, op_id, old, new | `history` (state.json, commits.log) | yes |
| A load_data commit's cells | `loads/` files (loadhist) | yes |
| Every committed structure operation with its version | `structure_history` | yes |
| When each version was committed, and by which server run | `commits` in state.json, `commit_times` | yes |

Missing: **who** committed, **which tool**, the sandbox's **name** (only its id is kept), and for a revert, **which version** it undid.

## What is added

### 1. A summary per commit ("about"), recorded when it commits

```json
{"ts": "2026-11-26T07:40:00Z", "run": "...",
 "by": {"session": 12, "kind": "socket", "client": "claude-ai", "client_version": "0.1.0"},
 "tool": "commit_sandbox", "sandbox": {"id": "sb12", "name": "Q3 forecast"},
 "reverts": 41}
```

- `by`: the connection that made the commit: its session number, its kind (socket, stdio or Explorer), and the name and version the client gave when it connected. A swarm runner that names each worker's connection gets a name per worker. People's identities come with the security milestone. Until then this is the program, not the person.
- `tool`: the call that made the commit: commit_sandbox, write_cells or copy_slice without a sandbox, load_data, load_dimension, batch, or for links that follow a rename in another model, that model's rename.
- `sandbox`: the committed sandbox's id and name (none for direct writes and loads). Where another connection created the sandbox, `created_by` gives that one too.
- `reverts`: set when the sandbox was made with `revert_version`.
- Stored with the commit's time: in the commit record (commits.log) and in `commits` in state.json, so it survives checkpoints. Small: about 200 bytes a commit.

### 2. An index kept in memory: per version, cells changed per cube

Built once when a model opens: one pass over `history`, the loads and `structure_history`. After that it is updated at each commit. It gives each version's cells per cube (and text cells), its structure operations, and which dimensions they touch. A cube's or a dimension's Activity then reads the index, not the history. Commits made before this change have their cells and structure but no `by`, `tool` or sandbox name, and show "not recorded".

### 3. Two Explorer calls (read-only)

- `activity {model, cube?, dimension?, by?, tool?, sandbox?, since?, until?, offset, limit}`: commits, newest first, at most 200 a page. Each gives version, time, by, tool, sandbox, reverts, cells by cube, and its structure changes shortened (first three names and a count, as the dimension Overview's line does). With `cube`: commits that changed its cells, plus rule and structure changes to it. With `dimension`: structure changes that name it, and changes to its attribute values (cells of `#_<Dimension>`).
- `activity_cells {model, version, cube, offset, limit}`: one commit's cells in one cube, with old → new, at most 200 a page, read from the history or the load's file.

### 3b. Searchable, by agents and people (asked for Nov 26)

- **Agents**: an `activity` tool with the same filters and answers as the Explorer's calls. With `version` and `cube` it gives that commit's cells. Read-only, so it is also answered in safe mode. The Python reference lists the tool and answers with an empty list, as it does for `server_log`.
- **Words**: `text` on `activity` finds commits whose record holds every word, in any case: who, the call, the sandbox, the cubes, the structure changes (element names included).
- **The server log** gets the same: `server_log` takes `text` (every word in the event) and `until`. The Logs tab has a search box, and the Activity tabs have one too.

### 4. The Explorer's Activity tabs

- **Model**, **cube** and **dimension**: a table, newest first, with when, version, who, tool and sandbox, and what changed (cells per cube, structure in a line). Paged, with filters for who, tool, sandbox and dates.
- Opening a row shows its structure changes in full and, per cube, its cells (old → new, paged).
- Each row names the call that undoes it: `create_sandbox revert_version=N`. The tab changes nothing.

## Rules

- **Bounded**: every list is paged. Nothing reads all cells. The index is built once.
- **Same answer at every level**: a commit listed on a cube is also listed on its model, with the same cells for that cube.
- **Honest about gaps**: commits made before this change say "not recorded" for who and tool, and are never guessed.
- **Access**: whoever can read the model sees its Activity, until the security milestone adds rights.

## Not in this step

- An `agent` label argument on the committing tools: next, once the swarm runner needs it (a runner can name each connection meanwhile).
- Activity for the server as a whole (the Logs tab covers the server).
- Search by cell ("who last changed this cell?"): explain_cell already gives a cell's history.

## Tests

- Commits through each tool record `by`, `tool`, `sandbox` and `reverts`; after a restart and after a checkpoint they are still there.
- The index matches a full count from the history, after random commits, loads, reverts and structure changes, and after a restart.
- `activity` at cube and dimension level lists exactly the commits that changed them; paging gives every commit once.
- `activity_cells` matches the history's old → new for that version.
- Old commits without a summary show "not recorded".
- Planted bugs: a cube's count from the wrong version; a dimension's attribute changes missed; a revert not marked; the summary lost at checkpoint; the wrong session named.

## Review

Checked against the code (Nov 26) before building. Changes made to the first draft:

1. **No new argument on the committing tools for now.** The first draft added an optional `agent` argument to every committing tool, for one connection shared by many agents. The swarm runner can meet that need by naming each connection. Moved to "Not in this step". The read tool `activity` was added after review, at the user's request that agents can search it.
2. **The index is rebuilt, not stored.** The first draft stored cells per cube in state.json. The history already holds them, and a second copy can disagree with it. Only what cannot be derived (`by`, `tool`, sandbox name, `reverts`) is stored.
3. **Long structure changes are shortened.** A 100,000-element load is one operation listing every name. Rows show the first three names and a count, as the dimension Overview does, and the full list opens on request, paged.
4. **Cubes are kept by number, not name.** A cube renamed later still matches its old commits. Rows show today's name, or "(deleted)".
5. **The Explorer's own commits are named.** Imports from the Explorer go through load_data with no agent session. They show as "Explorer", not as "not recorded".
6. **The cost is bounded.** One pass over the history when a model opens (1.2 million entries in the 100k-orders copy), then each commit adds its own entries only. The opening pass is measured when built, with a target of under 1 s for that copy. If it costs more, the index is built when Activity is first asked for.
7. **`tool` is the call, not the commit.** load_dimension and links that follow a rename commit through sandboxes of their own, so recording `commit_sandbox` would hide what happened. The call running when the commit is made is recorded instead (the Engine view already tracks it).
