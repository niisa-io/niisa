# Security model

Draft, Dec 11, 2026; the user's answers to its fourteen questions, Dec 21. **(planned)**: nothing here is built; it is built in 0.2. This is the whole of Niisa's security in one place: who may see and change what, at every level from the server down to a cell. Release 1 covers the server, models, cubes and sandboxes, designed and approved on Dec 9 in [identity-and-access.md](identity-and-access.md); that design stays there and is summarised here. The levels below it (dimensions, elements, attributes, cells, and rules, links and subsets as objects) are new in this draft. They are the security work of 0.2. The decisions at the end are the user's answers to the questions this draft asked.

## The levels

| Level | What a role can be given | Designed in | Status |
|---|---|---|---|
| Server | server admin: create, import, rename, delete and restore models; principals, roles and tokens; the server log; every session | [identity-and-access.md](identity-and-access.md) | approved Dec 9; Release 1 |
| Model | none (invisible), read, write (sandboxes, writes, commits), admin (structure, rules, links, subsets, revert and restore, export, delete) | [identity-and-access.md](identity-and-access.md) | approved Dec 9; Release 1 |
| Cube | overrides the model right either way, never above the model's write | [identity-and-access.md](identity-and-access.md) | approved Dec 9; Release 1 |
| Sandbox | its creator writes; a model admin may also read, commit or discard it | [identity-and-access.md](identity-and-access.md) | approved Dec 9; Release 1 |
| Token | narrows a principal: fewer models, a read-only ceiling, an expiry | [identity-and-access.md](identity-and-access.md) | approved Dec 9; Release 1 |
| Dimension | none (hidden, with every cube that uses it), read, maintain (its elements and attribute values, without model admin) | here: [Dimensions](#dimensions) | draft |
| Element | grants on an element or a subset; an allow-list per dimension, inherited down hierarchies | here: [Elements and cells](#elements-and-cells) | draft |
| Attribute | none (hidden) or read, per attribute; maintain follows the dimension | here: [Attributes](#attributes) | draft |
| Cell | lower-only grants over slices of a cube | here: [Elements and cells](#elements-and-cells) | draft |
| Rules, links, subsets | who may read their definitions; who may save subsets | here: [Rules, links and subsets](#rules-links-and-subsets) | draft |
| History, exports, the import folder | follow the levels above | here: [Everything else](#everything-else) | draft |

**One rule runs through every level:** the engine calculates over all data (rules, links, totals), and what it shows each caller is cut to that caller's rights. Calculation never depends on who asks, so every caller sees the same numbers for the cells they can read.

## What is already decided

- **Rights none, read, write and admin,** given to roles; principals belong to roles; tokens only narrow (Nov 13, Dec 9).
- **A cell's right is the lowest of its cube right and its element rights in every dimension** (design doc, Nov 13).
- **Element rights can be granted to a subset** (such as "Region = APAC"), so they follow structure changes. A subset with a data stage cannot carry rights: a number changing must not change who can see what (Nov 13).
- **Totals are calculated over all data,** hidden children included; a total is readable only with a right on the total element itself, and the documentation says a total reveals the sum under it (Nov 13).
- **Rules and links calculate over all data;** explain_cell and drill_through leave out what the caller cannot read and say so ("inputs you cannot read: N") (Nov 13, Dec 9).
- **Errors and search never reveal hidden names;** describe_model lists only what the caller can see; writes are checked when written and again at commit (Nov 13).
- **Object security is open,** never paid (Dec 3).

## Elements and cells

### Grants

An element grant is **(role, dimension, target, right)**. The target is one element or a subset without a data stage. A cell grant is **(role, cube, slice, right)**, where the slice names a subset or element in some of the cube's dimensions (the others are "all"), for example `Version = Budget, Month = Open Months: write`.

- **Element grants set what a role may see and change in a dimension.** Every cube that uses the dimension follows them.
- **Cell grants only lower a right, never raise it.** They narrow what element and cube rights allow in one cube: "Actual is read-only", "closed months are read-only", "this role sees Budget only". Lower-only keeps one place, the element grants, as the answer to "who can see this element", and keeps a cell grant from opening a hole nobody reviewed.

### Working out a right

For one principal and one cell:

1. **For each of the principal's roles:** the role's right on the cube (from identity-and-access), then the lowest of that and its element right in every dimension, then the lowest of that and every cell grant of the role whose slice holds the cell.
2. **Across roles: the highest.** A principal in "APAC planner" and "EMEA reader" can write APAC and read EMEA.

Per role first, then across roles, matters. Taking the highest element right per dimension across roles first, then the lowest across dimensions, mixes roles: with "write APAC, Products" in one role and "read EMEA, Services" in another, EMEA Products would become readable, though neither role can see it.

**Inside one dimension:**

- **A role with no element grant in a dimension is not limited by it.** Most dimensions (Month, Version, Measure) never need grants.
- **Once a role has any grant in a dimension, that dimension is an allow-list for it:** an element no grant reaches is none.
- **Grants flow down the hierarchy:** an element takes the right of its nearest granted ancestor, unless a grant names it (or a subset holding it) directly. Where grants conflict at the same depth (two grants naming the element, or two parents carrying different rights), the highest wins, as across roles.
- **A new element** takes its parent's right at once, so "APAC" grants cover a customer added under APAC with no admin step.

### What the caller sees

| Path | With element and cell rights |
|---|---|
| describe_model, hierarchies | Only elements the caller can read. Counts count only those. A readable element under a hidden parent shows under its nearest readable ancestor, or as a top. Attributes of hidden elements are not shown. |
| search_elements, close-match suggestions | Only readable elements. |
| read_slice, read_cells, export | Hidden elements are left out of the axes, as if not there. A cell whose elements are readable but a cell grant makes none reads as `no access`, distinct from empty. |
| A total over hidden children | Shows the full total (Nov 13). explain_cell says "inputs you cannot read: N". An admin who wants the total hidden grants none on the total. |
| explain_cell, drill_through, activity, diff_sandbox, validate_sandbox | Hidden inputs, cells and history entries are counted, never named or valued. |
| Rules | A rule whose text names an element the caller cannot read shows as "calculated by a rule", without the text. |
| A name the caller cannot read, given in any call | Refused as `unknown element`, the same answer as a misspelling, so a guess cannot confirm a name exists. |
| write_cells, load_data, copy_slice, copy_to_model | Every target cell needs write; copy sources need read. Refusals count the cells and name only readable elements. |
| A spread onto a total | Needs write on the total and on every cell the spread would change. If any is not writable, refused: "N cells under this total you cannot write". Spreading over the writable cells only would make the total mean something different to each role. |
| Links and rules, as calculated | Over all data (decided). The link's target cube follows its own rights. |
| export_model, structure tools, save_rule, save_subset | Model admins only, as in Release 1. A subset that carries a grant cannot be given a data stage while it does. |

## Dimensions

A role's right on a dimension, as an object:

- **none:** the dimension is hidden, and so is every cube that uses it (a cube right cannot raise this). For a dimension such as Employee, which carries pay.
- **read** (the default, from the model right): its elements, hierarchies and readable attributes, cut by element grants.
- **maintain:** add, move, rename and delete its elements, and set its attribute values (`add_elements`, `load_dimension`, `move_element`, `rename`, `delete_element`, `set_metadata` on its elements), in a sandbox, without model admin. Element grants still apply: a maintainer adds and moves only under elements it can write. This is for a master-data agent that keeps Customer and Product current and must not change rules, links or cubes.

Creating, deleting and restructuring dimensions and cubes stays model admin.

## Attributes

Per role, per attribute: **none** or **read** (the default). Writing attribute values follows the dimension's maintain right.

- **A hidden attribute is not there for the caller:** not in describe_model, not readable, not usable in read_slice's `where` or as a sort, refused as `unknown attribute`.
- **A hidden alias** cannot be used to name elements by that caller. If it could, a guess would confirm a value.
- **Rules that use a hidden attribute** (text attributes as elements in rule references) calculate over all data, like every rule.
- **A subset whose definition reads a hidden attribute** is hidden from that caller, because its members would reveal the attribute ("Salary over 100,000"). See subsets below.

## Rules, links and subsets

| Object | Who may read its definition | Who may change it |
|---|---|---|
| Rule | Anyone who can read its cube, unless its text names an element, attribute or cube the caller cannot read; then the cells show "calculated by a rule", without the text | Model admin |
| Link | Anyone who can read both its source and its target cube. A reader of the target alone sees "filled by a link from a cube you cannot read" | Model admin |
| Subset, shared | Anyone who can read everything its definition reads: elements, attributes, and for a data stage the cells it reads | Model admin |
| Subset, private | Its owner (a principal with read on the model) | Its owner |

**Private subsets** let any agent save the views it works with without model admin, as milestone 8 wanted, and without one agent's subset changing another's. A private subset cannot carry rights.

## Where grants live, and who changes them

The grants below the cube (dimension, element, attribute and cell grants) name a model's objects, so they live **in the model**, beside its rules and subsets:

- Renames rewrite them, deletes drop them, and they revert and restore with the model.
- They change through a sandbox, like a rule: diffed, validated (a grant naming a subset with a data stage is refused) and committed by a model admin.
- Each change is also written to the server's access log (who, when, before and after), so the access audit stays in one place.

Roles and principals stay in the server's access store (Release 1). A grant names a role by name. A role deleted from the store leaves the model's grants inert, and validation lists them.

## Speed

Rights must not slow anything on the master performance list.

- **A principal whose roles have no element or cell grants** in a model takes today's code path, unchanged. Admins and single-user servers stay at today's speed.
- **Otherwise, the rights are worked out once per (set of roles, dimension):** a level per element, kept until a grant or the dimension changes. A read filters its axes before reading any cell. A write looks up one level per dimension per cell, then the cell grants by subset membership, kept as bitmaps.
- **Target:** under 5% on reads and writes with grants in force, against the same call without, at full size; none on calls without grants. Measured, not assumed.

## Correctness

- **Both engines.** The Python reference implements grants and checks, and the differential tests compare refusals and filtered answers, as for model and cube rights.
- **A brute-force checker.** Random roles, grants, hierarchies and calls; every answer is compared with a cell-by-cell right worked out the slow way from this document's rules.
- **Planted bugs that must be caught:**
  - a read that ignores cell grants;
  - a total readable without a right on the total;
  - an error, count or suggestion that names a hidden element;
  - rights combined per dimension across roles instead of per role;
  - a spread that skips cells it cannot write.

## Everything else

- **History and activity:** entries for cells the caller cannot read are counted, never valued (as explain_cell). Revert and restore stay model admin.
- **Exports:** `export` writes only readable cells; `export_model` is model admin.
- **The import folder:** any role with write on a model can load any file in its import folder, and a refused row is quoted in the error. So a file there is readable, in effect, by every writer of the model. The documentation says so: keep files for other teams out of a model's import folder.
- **Descriptions and notes** (`set_metadata`) follow the object they describe.

## Build order

After Release 1's server, model and cube rights (identity-and-access steps 1 to 5):

1. **Element grants:** model format, renames and deletes, the allow-list and inheritance, and filtered describe_model, search and reads. Both engines, plus the checker.
2. **Writes:** writes, loads, copies and spreads checked, refusals that name nothing hidden, the recheck at commit.
3. **The leak paths:** explain_cell, drill_through, activity, diffs, validation, rule text.
4. **Cell grants,** lower-only, over slices.
5. **Dimensions, attributes, rules, links and subsets:** dimension none and maintain, attribute rights, definitions shown by the table above, private subsets.
6. **Measure** against the targets above, then a security review of the whole.

## Decisions (the user, Dec 21)

The user answered the fourteen questions on Dec 21. Thirteen follow the draft's recommendation; question 8 does not.

| # | Question | Decision |
|---|---|---|
| 1 | Where element and cell grants live | In the model: they follow renames, revert with it, and are changed by model admins in a sandbox; each change also goes to the access log |
| 2 | Several roles | Each role's right worked out first, then the highest across roles |
| 3 | A dimension with no grant for a role | Open until the role has a grant in that dimension, then an allow-list |
| 4 | Two parents, or two grants, giving an element different rights | The highest |
| 5 | A total over hidden children | The full total; hiding it is a grant of none on the total |
| 6 | A spread onto a total with cells the caller cannot write | Refused |
| 7 | Cell grants: lower-only, or able to raise a right | Lower-only |
| 8 | Data-driven rights (a status cube that locks a month, a right worked out by a rule) | **In 0.2** (the draft recommended not now). It needs its own design before build step 4; see [Data-driven rights](#data-driven-rights) |
| 9 | Rule text naming hidden elements | Hidden: "calculated by a rule" |
| 10 | A dimension right of none | Hides every cube that uses the dimension |
| 11 | A maintain right on a dimension, without model admin | Yes |
| 12 | Rights per attribute (none or read) | Yes; writing values follows dimension maintain |
| 13 | A link's definition shown to a reader of its target alone | No: "filled by a link from a cube you cannot read" |
| 14 | Private subsets, which never carry rights | Yes |

## Data-driven rights

A right that follows data: a month locked while a status cube says it is closed, or a right worked out by a rule. Decided for 0.2 (question 8); the design is still to write, before build step 4 (cell grants), and must answer at least:

- **Which value decides.** The committed base, never a sandbox's own value, so an agent cannot unlock a month by writing the status cell in its sandbox.
- **A lock that arrives while work is open.** A month closed while a sandbox is open: the sandbox's writes there are checked again at commit and refused.
- **Who may change the deciding cells.** Model admins only, or a role named for it; otherwise the lock protects nothing.
- **Grants that read data and grants that do not.** Today's rule that a subset with a data stage cannot carry rights (a number changing must not change who can see what) stays for element grants; data-driven rights are a separate, named kind, shown as such in the access log and in validation.
- **Speed.** The same targets as [Speed](#speed): a right that reads a cell is worked out once per base version, not per call.
