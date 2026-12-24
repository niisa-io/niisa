# Niisa Explorer: design

The Explorer is Niisa's browser view for people: modellers and analysts look through servers,
models, cubes and dimensions, read data in a pivot, and see why any number has its value. It is
built into the `niisa` binary (no install, works offline) and calls the same tools agents use,
so it shows exactly what an agent sees. This document is the design agreed with the user on
2026-11-22 from a clickable mock-up; the build follows the steps at the end.

Guiding rules: intuitive (no manual needed), fast (nothing waits on a whole dimension or cube),
informative (every number can explain itself), and safe at volume (see Large dimensions).

## Getting in and servers

- The serving instance prints a link carrying its token; opening it connects at once. Without a
  token the page asks for one (or the whole printed link).
- The Explorer holds several servers. **+ Add server** asks for a display name, address and
  token, with "remember on this computer" (token kept in the browser; otherwise forgotten when the
  tab closes). Each server shows a status light (connected, reconnecting, disconnected) and offers
  Connect, Disconnect, Reconnect and Remove. A dropped connection retries by itself.
- A server has a **display name** (`niisa serve … --name Production`), which the Explorer may
  override locally. Several servers make a single "connected to" header meaningless, so status
  lives on each server in the tree.
- A remote server answers the Explorer only if it allows the Explorer's origin
  (`--ui-allow-origin URL`) and should sit behind https.

## Layout

- **Header:** collapse sidebar (☰), ⌘K search across every connected server, Refresh, and a
  place for the signed-in user (security, later).
- **"Changed" banner:** the Explorer checks each model's version every few seconds; when data or
  structure changed it says so (with who committed) and offers Refresh, never silently showing
  stale numbers.
- **Sidebar:** a filter box, **★ Favourites** (star any item), then the tree:
  Servers › Models › Cubes / Dimensions. Levels load when opened. Right-click any item for
  Export, Import, Copy to another model, Favourite, Refresh (Rename and Delete later).
- **Main pane:** clickable breadcrumb path with **← Back**, the object's title, and tabs.
  The address bar keeps the place (a refresh or a shared link without the token lands on the same
  object and view).

## Objects

- **Server:** Connection (display name, address, status, token, Connect/Disconnect/Reconnect,
  Remove), models, open sandboxes, uptime, memory; **Reload from disk** re-reads every model's
  committed state in the process (confirmed first; refused while sandboxes are open).
- **Model:** Overview (version, counts, how cubes feed each other, including links between
  models), Links (each link's source, pins, map, and the full rules that read it), Activity.
- **Cube:** Overview (dimensions in order, cells, type), Rules (numbered, colour-coded,
  collapsible, with descriptions, what each reads, and "show the cells it calculates"), Data
  (the pivot), Activity.
- **Dimension:** Elements, Attributes, Subsets (save, edit, delete later). Elements shows every
  element in hierarchy form: totals open and close with ▸ / ▾ (open level by level, or all), each
  row with its type glyph, data type and level, and one column per attribute holding the values;
  columns sort, a search finds any element and opens the path to it; children and attribute
  values are read only for the rows on screen, so it holds up for any size.
- **Activity** (with logging): who changed what, as agent or person, when, through which tool
  and sandbox, with the cells and structure changed (old → new) and rule edits; filter by agent,
  object and date; diff per commit.

## The pivot (Data tab)

- **Views** bar: select, Save, Save as, Delete (when views arrive). **Maximise** hides the
  sidebar and heading for the grid.
- **Defaults:** every dimension is a title except the second-last (rows) and the last (columns).
  Rows and columns start at the top elements, never at every leaf.
- **Titles** bar: one pill per title dimension showing its element (and subset). Drag a pill onto
  the grid's row corner or its column strip (a green guide shows where it lands) and back.
  Several dimensions stack on rows or columns.
- **Pills:** clicking the middle opens the element picker; ▾ or right-click opens the options:
  show as (element name or any attribute), order, choose elements, use a subset, back to titles,
  swap rows and columns.
- **Totals** show ▸ at their left on rows and columns; click to open their children in place
  (indented), ▾ to close.
- **Grid:** every column sorts; empty rows can be suppressed; cells coloured by kind (input,
  rule, total); 100 rows at a time with the true count and "next 100".
- **Cell properties:** right-click a value; a movable window shows the cube, every dimension's
  element, value, kind, rule target, type, writable, last change, security, why it has its value
  (formula, what it reads, for a link the source cell in the other model), history, and actions
  (trace further, open its leaves, copy reference). A left click only selects.

## The element picker

One picker for titles, rows and columns, as a movable, resizable window (⤢ enlarges it).

- Type to find (focused on open; names and aliases; ↑ ↓, Enter, Esc). Level switch (all, top,
  leaves), order (hierarchy, A–Z), display alias, **Subsets** (standard and the model's own, each
  with its count and whether static or dynamic). Recent picks as one-click chips.
- A **title** takes one element: pressing it picks it and closes the picker; a subset narrows the
  choices.
- **Rows and columns** take a selection: tick elements, All, None, **Select all N matches**; a
  subset puts its elements on the axis and keeps following it.
- With the grid's zero suppression on, the picker lists only elements with a value in the view
  (read as the grid reads, `read_grid`, for the elements listed only); **≠0** shows every element.

## Large dimensions

Every picker and list must hold up for dimensions of any size, even in the data preview:

- searching runs on the server (`search_elements`); the page never downloads a whole dimension;
- at most about 50 elements are drawn at a time (200 in an enlarged picker), with honest counts;
- a large selection ("all leaves under X", "every match of EMP-1") is kept as a rule, not a list;
- axes start at top elements; the grid draws 100 rows at a time;
- the tree and the Elements tab load and draw in pages.

## Export and import

Right-click a server, model, cube or dimension:

- **Export:** a model as a folder (structure and data, or structure only) or its activity log; a
  cube's inputs, the current pivot, or its rules; a dimension's elements and hierarchies,
  attribute values or subsets. CSV, Parquet, JSON or a zip.
- **Import:** a model folder; cube data through `load_data` (set, add or clear the slice, dry run
  first, into a new sandbox); a dimension's elements, hierarchies and attribute values.

Built in step 5: export of a cube's inputs (CSV), its rules (text), a dimension's elements and
hierarchy, and its attribute values (CSV); import of cube data from a CSV file through
`load_data` (dry run, then a load that commits, since load_data does not load into sandboxes).
Later: model folders, the current pivot, subsets, the activity log, Parquet/JSON/zip, clearing a
slice on import, importing dimensions and attribute values, and loading into a sandbox.

## Later

Security (sign-in; model, cube, dimension and element security), audit trails, saved views,
subset editing, typing values in a sandbox.

**Exports without a limit (must do; user, 2026-11-23):** today a cube or view export is built in
memory and capped at 1,000,000 cells, which a small model can exceed. Stream it instead: the
browser downloads straight from the server (a form post, so the token stays out of the address),
which writes rows as it reads them; nothing holds the whole file. While it streams the model is
busy, so agents wait (about 10 s for 10 million cells); a later step can export from a snapshot so
agents do not wait. Until then the export dialog states the limit and names `niisa dump`.

**Seeing sandboxes before they are committed** (user, 2026-11-22): today the Explorer reads only
committed data, and a banner offers Refresh within 10 seconds of a commit. Add a sandbox picker
per model: list the open sandboxes (name, who opened it, age, cells changed), read the pivot and
Cell properties as one of them, and mark the cells that differ from the base (old → new on
hover). Read-only; build it together with typing values in a sandbox.

## Build steps

1. **Shell:** servers and connection, tree, tabs, breadcrumbs and Back, favourites and filter,
   ⌘K, changed banner, collapsible sidebar; server `--name`, server information, allowed origins.
2. **Cube:** Overview, Rules, Links, Cell properties window.
3. **Pivot:** titles and pills, drag and drop, the picker window, subsets, opening totals,
   sorting, suppression, paging.
4. **Dimension:** the Elements tree grid with attribute columns (paged children for large
   dimensions), Attributes, Subsets.
5. **Server and files:** Reload from disk; Export and Import.
