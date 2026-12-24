# Model format

A niisa model is a directory with a `model.json` file and, optionally, a `data/` folder of starting values. `niisa compile MODEL_DIR` checks the model and writes the engine directory that `niisa serve` runs. This page describes format 1, the format to write. [`examples/pnl-fx/`](../examples/pnl-fx/) is a complete model in it.

```text
my-model/
  model.json                     the model document (required)
  data/<Cube>.csv                starting input cells for a cube (optional)
  data/<Dimension>.attributes.csv  starting attribute values (optional)
```

A model can start with no data at all and receive every number through MCP (`write_cells`).

## The model document

```json
{
  "format": 1,
  "name": "fy27_group_pnl",
  "description": "FY2027 group P&L budget, reported in AUD.",
  "settings": {"max_new_spread_cells": 1000},
  "dimensions": [ ... ],
  "cubes": [ ... ]
}
```

| Key | Meaning |
|---|---|
| `format` | `1`. A document without `format` is read as format 0 (below). |
| `name` | The model's name (default `model`). |
| `description` | Shown by `describe_model`. |
| `settings` | `max_new_spread_cells` (default 1000): the most empty cells one spread may fill. `decimal` (`"."` or `","`, default `"."`): the decimal separator `load_data` reads unless a load names one ([loading](loading.md)). `max_rule_fan_cells` (default 100000): the most cells one driving cell of another cube, or a rule of numbers alone, may make (see Rules). |
| `dimensions` | The dimensions, each an object (below). |
| `cubes` | The cubes, each an object (below). |
| `links` | Cubes holding a slice of another model's cube, each an object (Links, below). |

Format 1 refuses a key it does not know, naming the closest valid key, so a misspelling is an error rather than silently ignored.

**Names** are matched without regard to case or repeated spaces, and an element's aliases resolve like its name. Names starting `#_` are reserved for what niisa generates, such as the standard subsets and attribute cubes.

## Names

Names of dimensions, hierarchies, elements, attributes and cubes can hold letters, digits, spaces and signs: `:` `,` `!` `;` `'` `"` `+` `/` `#` `~` and paired brackets all work, also in a rule's references, written as they are (`[Plan: 2027, Measure:Sales]`, `[Item:x[1]]`). On the way in, tabs, line breaks and runs of spaces become one space, and outer spaces are dropped. Names compare ignoring case and spacing, so `Sales` and `sales` name the same element: a second outline line or load row with it gives that element a second parent rather than making a new one.

A structure change (any tool, or a load) is refused, as a `StructureError` naming the name and the rule, when it makes a name that:

- is empty;
- starts with `#_`, kept for the names niisa makes;
- is longer than 255 characters;
- has square brackets that do not pair up, or is wholly in `[ ]` or `{ }`, which a rule would read as its own.

Names a model already has keep working; `niisa check` lists them ([running](running.md)). The Explorer shows these rules beside its name boxes (ⓘ) and beside a refusal.

## Dimensions

```json
{
  "name": "Account",
  "description": "P&L. Costs are stored positive and subtracted by weight.",
  "hierarchies": {
    "P&L": ["EBIT",
            "  EBITDA",
            "    Revenue",
            "      Product Sales",
            "      Services",
            "    -Cost of Sales",
            "  -Depreciation"]
  },
  "elements": {"Headcount": {"type": "fixed(1)", "unit": "FTE", "aliases": ["FTE"]}},
  "attributes": {"Code": {"kind": "alias"}},
  "default": "EBIT",
  "subsets": {"Costs": {"hierarchy": {"below": "Cost of Sales", "leaves": true}}}
}
```

| Key | Meaning |
|---|---|
| `name` | Required. |
| `description` | Shown by `describe_model`. |
| `hierarchies` | Named outlines, one top element each (below). A dimension can have several, and a leaf can sit in more than one. |
| `consolidations` | Parents given directly instead of as an outline: `{"Avg": [["Jan", "1/2"], ["Feb", "1/2"]], "Spare": ["Feb"]}`. |
| `elements` | A list of names, or an object of name to metadata. Elements not placed in any hierarchy are standalone leaves. |
| `attributes` | Attribute declarations (below). |
| `default` | The element a cell stands at when a request leaves this dimension out. |
| `display_alias` | An alias attribute of this dimension (see Attributes). `explain_cell`'s formula shows each element by this alias where the element has a value for it, else by its name. Other answers show names. |
| `subsets` | Named subsets of the dimension (below). |
| `deleted_elements` | Elements deleted through MCP (`delete_element`). Each keeps its id, so committed history stays valid, and nothing can name it. Leave the list as it is when editing the file. |

**Outlines** indent two spaces per level. A prefix before a name sets its weight in its parent:
- no prefix or `+`: added;
- `-`: subtracted (costs under a profit total);
- `~`: weight 0 (listed, not summed);
- `*w ` followed by a space: weight `w`, a number or fraction, such as `*1/12 Jan`.

**Element metadata** takes `description`, `unit`, `aliases` (a list), `attributes` (values for declared attributes) and `type`:
- **`fixed(n)`:** an exact decimal with `n` places. This is the default, `fixed(2)`.
- **`float`:** a ratio. Float cells are not summed, so they need weight 0 under a total.
- **`text`:** a leaf that holds text, up to 64 KB.

A cell's type comes from the first of its cube's `type_dimensions` whose element sets one.

## Attributes

An attribute is a value per element, such as an entity's currency. Declare it on the dimension, then give values on the elements or in `data/<Dimension>.attributes.csv` (columns `element, attribute, value`):

```json
"attributes": {"Currency": {"kind": "text"}, "Code": {"kind": "alias"}, "Exclude FX": {"kind": "numeric", "type": "fixed(0)", "description": "1 leaves the entity out of FX translation."}},
"elements": {"UK Ltd": {"attributes": {"Currency": "GBP", "Code": "E02", "Exclude FX": 0}}}
```

| Kind | Meaning |
|---|---|
| `text` | A label or code. |
| `alias` | Another name for the element, accepted wherever its name is. Must be unique in the dimension. |
| `date` | A date, given as `"2025-11-13"` or `"13 Nov 2025"` and kept as `2025-11-13`; anything else is refused (all-number forms such as `11/12/2025` too: day and month order differ by country). Rules read it as a day number. |
| `numeric` | A number, with a fixed type (`fixed(0)` for flags and codes). Rules can read it: `attr(Entity, "Exclude FX")`, or in full `#_Entity![#_Entity_:Exclude FX]`. |

An attribute can have a `description`: what it means, where its name does not say (`"Grp2"`, `"Flag"`). Agents read it in `describe_model` when they choose an attribute for a rule, filter or link, so give one unless the name is plain (`Currency` needs none). `add_attribute` takes it, `set_metadata` with `dimension` and `attribute` changes it (`""` clears it), and the Explorer's Attributes tab shows and edits it. A rename keeps it.

In format 1 an element can only have values for declared attributes.

## Subsets

A subset is a named list of a dimension's elements, worked out when used. Each stage is optional, and they apply in this order:

| Stage | Example |
|---|---|
| `hierarchy` | `{"below": "Group", "leaves": true}`, `{"above": "Sales"}`, with `depth`, `totals`, `level` |
| `text` | `{"regex": "^AU"}` on names, or `"on": "<text or alias attribute>"` |
| `where` | `{"Region": "APAC"}`, `{"Name": {"contains": "fab"}}` on text (ignoring case), or `{"Size": {">": 100}}` on numeric attributes |
| `data` | `{"cube": "PnL", "cell": {...}, "top": 10}` (or `above` / `below` a value) |
| `picklist` | `{"elements": ["A", "B"], "mode": "only"}` (or `add_front`, `add_end`) |
| `sort` | `{"by": "name"}` (or `definition`, `attribute`, `value`), `"descending": true` |

Every dimension also has the standard subsets `#_All`, `#_Leaves`, `#_Totals`, `#_<root> tree` for each top element, `#_Level n` and `#_Default`. A `read_slice` axis can name any subset, and a rule's target can name one whose members do not change with data (see Rules).

## Cubes

```json
{
  "name": "PnL",
  "description": "Group P&L in local currency and AUD.",
  "dimensions": ["Entity", "Account", "Time", "Version", "Currency", "Measure"],
  "type_dimensions": ["Measure"],
  "default_type": "fixed(2)",
  "rules": [
    {"rule": "rule fx_to_aud for leaves: [AUD Amt] = [Local Amt] * FX![Rate]",
     "description": "Translate local amounts to AUD at the month's rate."}
  ]
}
```

| Key | Meaning |
|---|---|
| `name`, `dimensions` | Required. A cell names one element from each dimension. |
| `description` | Shown by `describe_model`. |
| `type_dimensions` | The dimensions whose elements set a cell's type, in order. |
| `default_type` | The type of cells no element types; fixed only (default `fixed(2)`). |
| `rules` | The cube's rules, in order (below). |

## Links

A link is a read-only cube in this model that holds a slice of a cube in another model served with it (a models folder). Rules read it like any cube.

```json
"links": [{"name": "Payroll Link", "model": "HR", "cube": "Payroll",
           "pins": {"Payroll Measure": "Gross Salary"},
           "map": {"Versions": "Version",
                   "Years": {"dimension": "Month", "attribute": "Year"},
                   "Months": {"dimension": "Month", "attribute": "Mon"}}}]
```

and a rule that reads it: `rule wages for leaves: [Wages and salaries, Client:No Client] = Payroll Link![]`.

| Key | Meaning |
|---|---|
| `name`, `model`, `cube` | Required: the link cube's name, and the model and cube it reads. |
| `map` | Required. Its keys are this model's dimensions, in order: the link cube's dimensions. Each takes its element from a source dimension: the element of the same name (or alias), or, with `attribute`, the element that attribute's value names. |
| `pins` | Source dimensions read at one element. |
| `type` | The link cube's type (default `fixed(2)`). |
| `description` | A note on the link. |

Source dimensions neither mapped nor pinned are summed, read at the element a read would use: their default, else the top of their first hierarchy, else their one top element. A source cell whose elements name nothing here is left out, and values landing on the same cell add up. The server fills links when it loads and after every change to the source's committed base, writing only the cells that differ; a sandbox keeps the values it branched with until it is refreshed. Writing to a link cube is refused, and so is renaming a model a link reads. Two models may read each other through links (finance reading Gross Sales from sales while sales reads FX rates from finance); what is refused is rules that read each other round in a circle through links, checked on the cells each rule calculates and each link reads (a link's pins fix its cells, a dimension mapped by name carries them, anything else counts as every element). A commit that would make such a cycle is refused, naming the rules (`Rules in models A, B read each other through links in a cycle: ...`). Links are filled again until nothing changes. `explain_cell` on a cell that reads a link lists the source cells behind it (`from`), and `describe_model` shows each link's pins and map.

## Rules

```text
rule <name> for leaves|totals|all: <target> = <expression>
```

A rule is written as a string, or as an object with a description: `{"rule": "...", "description": "..."}`. describe_model and explain_cell show the description beside the rule.

| Level | Calculates | Typical use |
|---|---|---|
| `for leaves` | leaf cells; their results add up into totals like inputs | FX translation, price × quantity |
| `for all` | every cell of the target, totals from totals | ratios such as margin % |
| `for totals` | only cells with a total in them; the leaves keep their inputs | an average shown at totals |

- **Target.** A reference in this cube, such as `[AUD Amt]` or `[Reporting Amt, Account:Revenue]`. In a `for leaves` rule a total in the target stands for its leaves; in `for totals` and `for all` it means exactly that element. So `rule fte_year for totals: [FTE, Month:FY27] = [Month:Jun-27]` shows June's figure in the year, at every employee and cost centre level, while months and quarters still add up.
  - A target can list elements, `[Budget, Product:{Product 1, Product 2, Product 3}, Value]`, to cover each of them: braces holding a comma are a list (names and aliases, spacing and case as names compare; a name holding a comma is read whole, the longest run that names an element), and the list needs its dimension before the braces. A list names elements in a target only, not in references it reads.
  - A target can name a subset, `[AUD Amt, Account:{FX Accounts}]`, to cover each of its members. The subset must be fixed by structure: a hierarchy stage, patterns on names, or a picklist. A subset that changes with attribute or cell values is refused.
- **Names in references** are written exactly as they are, spaces, apostrophes, commas, colons and balanced brackets included: `[Final Forecast]`, `[Owner's Share]`, `[Ratio (x, y), Reporting Amt]`, `[Account:Rate: Plan]`, `[Mix [a]]`. niisa reads a reference against the cube's names: from each comma it takes the longest run of text that names an element (or subset), and `Dimension:` is a qualifier when the text before the colon is one of the cube's dimensions, read before the whole text as a name. Matching ignores case and repeated spaces, and aliases work. A name that is wholly in braces (`{X}`) is read as a subset.
- **References.** `[Revenue]` reads the cell being calculated with Revenue in place of its account. `[Dim:Element]` qualifies a name that is in more than one dimension. `FX![Rate]` reads another cube. Dimensions it shares with this cube follow the cell; the others must be named unless they have one element. Never name a shared dimension in the reference: `FX![Currency, Rate]` looks for an element called Currency; `FX![Rate]` already reads the cell's own currency.
- **Expressions.** Numbers, references, `+`, `-`, `*`, `/`, `^`, brackets, comparisons, `and`, `or`, `not`, and the functions below. From loosest to tightest: `or`, `and`, `not`, a comparison, `+ -`, `* /`, unary minus, `^`. So `not [A] > 1 and [B] = 0` is `(not ([A] > 1)) and ([B] = 0)`, and `-2 ^ 2` is -4. Comparisons do not chain: write `[A] < [B] and [B] < [C]`. `^` groups right to left.
- **Conditions.** A comparison is 1 where it holds and 0 (empty) where it does not; `if`, `and`, `or` and `not` treat any non-zero value as true and empty as false (empty counts as zero). So `if([Sales] > 100, [Sales] * 0.05, 0)`, and `[Bonus] = [Sales] > 100` stores 1 where Sales is over 100.
- **Empty unless a test holds.** To fill only some of a rule's target, end with `0`: `if(attr(Entity, "Currency") = Currency, Sales![Revenue], 0)` leaves the other currencies empty, because a zero result is empty. Prefer this to `stet`, which would make the other cells inputs that anyone can write.
- **Elements as values.** A dimension's name stands for the cell's element in it, and a quoted name for an element: `if(Cost Centre = "CC1", [Rate] * 2, [Rate])`. Names and aliases match as in references, and a misspelt name is refused when the rule compiles, with the closest matches. Elements compare only with `=` and `<>`, and only with elements of the same dimension; `isleaf`, `level` and `isancestor` take them. A quoted name that more than one dimension has is written `"Dim:Element"`. `isancestor("Total")` tests the cell's own element, and is false for Total itself.
- **Which cells conditions create.** A leaf `if` cell exists where one of its branches can be non-empty; the condition alone decides only when no branch reads a cell (`if([Sales] > 100, 1, 0)` exists where Sales does). A comparison exists where either side does, so `[A] < 5` is empty, not 1, where A is empty: test for empty with `isempty`, which, like `not`, counts as a number and covers the whole target.
- **stet: cells people type.** As a branch of `if` or `ifempty`, `stet` hands the cell back to people: there the rule does not calculate it, and it is an ordinary input (writable, stored, summed into totals). `if(Version = "Actual", stet, [Units] * [Price])` lets Actual be typed and calculates the other versions. A total where a rule stets consolidates. A write is accepted where the rule stets once the whole write is applied, so a flag and the value it unlocks can go in one call; elsewhere it is refused, naming the rule. Clearing a typed value is always allowed. An input stays stored while the rule calculates the cell, and shows again when the condition flips. `stet` never falls through to a later rule, and cannot stand inside a calculation or a condition.
- **input([X]): the typed value under a rule.** `input([X])` reads the value typed into cell X where a rule with `stet` covers it, even while the rule calculates X. An override that a typed value wins and clearing brings back: `[Forecast] = if(input([Forecast]) <> 0, stet, [Units] * [Price])`. It reads leaf cells of a cube that has a rule with `stet` (else the rule is refused: read `[X]` itself); at a total it gives empty. explain_cell shows a cell where a rule stets as an input with `stet_rule`, and `input([X])` in its formula. Spreading a total over cells where a rule stets is not supported yet.
- **Attributes: attr(Dim, "Attribute").** The attribute of the cell's element in Dim: `attr(Entity, "Exclude FX") * [Amount]`. It reads the attribute cube's cell `#_Entity![#_Entity_:Exclude FX]`, so a value changed with write_cells recalculates the rules that read it. A text attribute is not a number: compare it with a quoted text, as names compare (case and spacing aside): `if(attr(Account, "Type") = "Revenue", [Amount], -[Amount])`; or with an element: `attr(Employee, "Home Centre") = Cost Centre`; or test it with `isancestor("Sales Division", attr(Employee, "Home Centre"))`.
- **A rule for elements with an attribute value.** A rule's target names elements or a subset fixed by hierarchy, names or a picklist; to apply a rule where an attribute has a value, test it and stet elsewhere: `[Bonus] = if(attr(Entity, "Region") = "APAC", [Sales] * 0.02, stet)`. The other cells stay inputs.
- **Previous and next periods: prev(Dim) and next(Dim).** In a reference, `Period:prev(Period)` reads the element before the cell's at the same level, in definition order across the whole dimension (the month before October is September, across quarters and years); `prev(Period, 3)` three before, `next(Period)` the one after. Before the first (or after the last) the reference reads empty. Rules may then read each other along that dimension, so a balance rolls forward in two rules: `[Opening] = if(Period = "M00", stet, [Closing, Period:prev(Period)])` and `[Closing] = [Opening] + [Movement]`, the first period's opening typed in. Rules that read each other must do so one way along one dimension (all prev, or all next); reading each other otherwise is refused as a cycle. So is a rule in such a chain that reads a total of that dimension from the others (`[Opening, Period:parent(Period)]`, or `[Opening, Period:Q1]`): a total holds later periods too, so its cells would read themselves. Read such a total from a measure or cube the chain does not calculate. This holds across cubes too: rules of different cubes (or, through links, of different models) that read each other's cells round in a circle are refused, naming the rules; rules that only touch different cells are not.
- **Dates.** A date in a rule is a day number, the spreadsheet serial day (1 Jan 2025 is 45658), so dates compare, subtract and take `min` and `max`. `attr(Employee, "Start Date")` of a date attribute is its day number; `date("13 Nov 2025")` is a fixed date; `date(attr(Employee, "Hired"))` reads a text attribute or text cell as a date (empty where it is not one, which rule_warnings name: `not a date`). `days(start, end)` is end minus start; `overlap(start, end, period start, period end)` the days two ranges share, both ends included: `[FTE Days] = overlap(attr(Employee, "Start Date"), ifempty(attr(Employee, "End Date"), date("2099-12-31")), attr(Month, "Start"), attr(Month, "End")) * [Assigned]`. Give months their dates as date attributes (`Start`, `End`) until time templates make them.
- **Lookups: an element read per cell.** In a reference, an element position can be given by a value read at the cell, after the dimension's name: `[Amount EUR] = [Amount] * FX![Rate, Currency:attr(Entity, "Currency")]` reads each entity's own currency rate. A lookup can be `attr(...)`, any reference to a text cell (`Currency:Settings![Entity Currency]`), a reference to a number that names an element by its digits (`Year:Settings![Plan Year]`: 2025 names "2025"), or `parent(Dim)`, the parent of the cell's element (its first parent as defined): `[Share] = [Sales] / [Sales, Region:parent(Region)]`. Text names an element by name or alias. Where the text is empty, names no element, or the number is not whole, the reference reads empty, and validate_sandbox's rule_warnings name the cell and what it read (`(no element: "EURO")`). A rule cell with a lookup exists where the looked-up value is filled and the rest of the rule says so; changing the text, the number or the cube looked into recalculates the cells that read them. Lookups go in the references a rule reads, not in its target; text calculated by a rule cannot be looked up yet.
- **Division.** `a / b` gives empty when `b` is zero or empty, never an error.
- **Empty.** Empty counts as zero in arithmetic, and a zero result is empty.
- **Rule order.** A cell takes its value from the first rule, in the order listed, whose target contains it.

| Function | Written | Gives | Cell exists where | Example |
|---|---|---|---|---|
| `safe_div` | `a / b` | a divided by b; empty when b is zero or empty, never an error (format 1 writes a / b) | the numerator | `[Margin] / [Revenue]` |
| `allocate` | `allocate(pool, driver, driver total)` | shares a pool out in proportion to driver / driver total, rounding each pool's parts together so they sum to the pool (the whole expression of a rule for leaves) | every argument | `allocate(Rebates![Total Rebates], [Gross Sales], [Gross Sales, Customer:Total Customers])` |
| `min` | `min(a, b, ...)` | the smallest of its arguments (empty counts as zero) | any argument | `min([Local Amt] * FX![Rate], 350)` |
| `max` | `max(a, b, ...)` | the largest of its arguments (empty counts as zero) | any argument | `max([Forecast], 0)` |
| `abs` | `abs(a)` | the value without its sign | its argument | `abs([Variance])` |
| `if` | `if(condition, b, c)` | b where the condition is true (non-zero), else c; the cell exists where a branch can be non-empty | either branch (no branch reads a cell: the condition) | `if([Sales] > 100, [Sales] * 0.05, 0)` |
| `=` | `a = b` | 1 where a equals b, else 0 (empty counts as zero) | any argument | `[Actual] = [Budget]` |
| `<>` | `a <> b`, `a != b` | 1 where a differs from b, else 0; also written != | any argument | `[Actual] <> [Budget]` |
| `<` | `a < b` | 1 where a is less than b, else 0 | any argument | `[Stock] < [Reorder Level]` |
| `<=` | `a <= b` | 1 where a is at most b, else 0 | any argument | `[Spend] <= [Limit]` |
| `>` | `a > b` | 1 where a is greater than b, else 0 | any argument | `[Sales] > 100` |
| `>=` | `a >= b` | 1 where a is at least b, else 0 | any argument | `[Hours] >= 38` |
| `and` | `a and b` | 1 where both sides are true (non-zero), else 0 | every argument | `[Sales] > 0 and [Margin] < 0` |
| `or` | `a or b` | 1 where either side is true (non-zero), else 0 | any argument | `[Sales] > 0 or [Orders] > 0` |
| `not` | `not a` | 1 where its argument is false (zero or empty), else 0 | everywhere in the target (it counts as a number) | `not [Closed]` |
| `isempty` | `isempty(a)` | 1 where its argument is empty (or zero), else 0 | everywhere in the target (it counts as a number) | `if(isempty([Override]), [Calculated], [Override])` |
| `ifempty` | `ifempty(a, b)` | a where it is non-empty, else b | any argument | `ifempty([Override], [Calculated])` |
| `round` | `round(a, n)` | a rounded half-even to n decimals (n from -18 to 18; -2 rounds to hundreds) | its first argument | `round([Price] * 1.1, 2)` |
| `^` | `a ^ n` | a to the power n, for a whole n from -1000 to 1000; 0 ^ 0 is 1 | its first argument | `[Opening] * (1 + [Rate]) ^ [Years]` |
| `isleaf` | `isleaf(Dim)`, `isleaf("Element")` | 1 where the element is a leaf, else 0 | everywhere in the target (it counts as a number) | `if(isleaf(Month), [Amount], [Amount] / 12)` |
| `level` | `level(Dim)` | the element's level: 0 for a leaf, a total one more than its highest child | everywhere in the target (it counts as a number) | `level(Account) = 2` |
| `isancestor` | `isancestor("Total")`, `isancestor("Total", Dim)` | 1 where the element (by default the cell's own) is anywhere under the total, in any hierarchy, else 0 | everywhere in the target (it counts as a number) | `if(isancestor("Sales Division"), [Bonus Rate], 0)` |
| `days` | `days(start, end)` | the days from the first date to the second (end minus start) | every argument | `days(attr(Employee, "Start Date"), attr(Month, "End"))` |
| `overlap` | `overlap(start, end, period start, period end)` | the days two date ranges share, both ends included: start, end, then the other range's start and end | every argument | `overlap(attr(Employee, "Start Date"), attr(Employee, "End Date"), attr(Month, "Start"), attr(Month, "End"))` |

`niisa functions` prints this table as JSON, from the same registry the engine uses.


niisa checks rules when the model compiles. It refuses:
- unknown or ambiguous names, with the closest matches;
- cycles between rules;
- references to another cube that leave a dimension unpinned;
- rules that read or calculate text.

You never declare which cells feed a rule: niisa works that out from the rule text. A leaf cell a rule calculates exists where the rule's references can make it non-empty: a product needs every factor, a sum, `min` or `max` any term, a division its numerator. At each step the strongest kind of reference decides: references to the rule's own cube, else references to other cubes; numbers never do.

- `[Local Amt] - 1` is 499.00 beside a Local Amt of 500.00 and empty, not -1.00, beside an empty one; `[Local Amt] * FX![Rate]` exists where Local Amt does.
- A rule that reads only other cubes exists where they are non-empty. `[FTE] = #_Employee![#_Employee_:Default FTE] * Assignment![Flag]` exists wherever an employee has an assignment flag, for every version and month of the target (the dimensions Assignment does not have), even in an otherwise empty Payroll cube.
- A rule of numbers alone, such as `[Bonus, Version:Budget] = 100`, covers every leaf of its target.

Each cell of another cube that drives a rule fans out over the target's dimensions it lacks, and a rule of numbers alone covers its whole target. Either is refused when it would make more than the model's `max_rule_fan_cells` cells (default 100,000): name elements in the target or the reference, or read a cube that shares more dimensions.

## Data files

`data/<Cube>.csv` (or `.parquet`) holds starting inputs: one column per dimension of the cube, named as in the model, plus `value`.

```text
Currency,Time,Version,FX Measure,value
GBP,Jul-26,Budget,Rate,1.950000
```

Rows are checked as `write_cells` checks a write. Each must name existing elements, be a leaf no rule calculates, and have no more decimals than the cell's type allows.

## Changing a model after committing data

Rules, labels, subsets and additions (elements, dimensions, attributes, cubes) can change through MCP while the server runs, in a sandbox, reviewed and committed like data (docs/sandboxes.md). So can **renames**: `rename` renames an element, dimension, cube or attribute, and everything that names it follows in the same sandbox: outlines and consolidations, element lists and metadata, defaults and display aliases, attribute values, subsets, cube dimension lists, this model's links, the generated `#_Dim` / `#_Dim_` names, and rule texts, rewritten only where they name it (the answer lists each rule rewritten). The renamed thing keeps its id, so its data and history stay; reverting the commit renames it back. Aliases are left alone; a new name that an element, alias or `#_` name already has is refused. When the commit renames something another model's link reads (its cube, a mapped or pinned dimension, a pinned element, a mapped attribute), that model's link follows: the server commits a `relink` change there as its own version, the commit's answer lists it under `links_followed`, and the link keeps reading the same cells. So can **moves**: `move_element` takes an element, with what is under it, from one parent to another (`from` and `to`), reweights it where it is (`from` = `to` with `weight`), puts it under a further parent as well (`to` only) or takes it out of one (`from` only), before a given sibling or last. Every listing of the parents' children follows, in outlines and consolidations. Its id and cells stay; the answer lists the totals whose make-up changes (`totals_changed`). Putting something under a leaf, under itself or what is below it, or taking out a total's only child is refused. Reverting the commit moves it back to its weight and place. And **element deletes**: `delete_element` takes the element out of every parent and the element list into the dimension's `deleted_elements` list, where it keeps its id. It is refused while a rule, subset, link or the dimension's default names it (the error lists each, so change those first), or when it is the dimension's last element. A hierarchy it tops goes with it, and a total whose last child it was becomes a leaf (a total holds no inputs, so nothing is lost). Its input cells and attribute values are cleared in the sandbox (`cells_cleared`, per cube in `cells_cleared_by_cube`; `diff_sandbox` shows them); a deleted total's children stay, standalone if they have no other parent. `totals_changed` lists the totals above it. Reverting the commit brings it back with its id, cells, parents and metadata; `undo_structure` in the sandbox does the same. `delete_cube` and `delete_dimension` mark the cube or dimension `"deleted": true` in the document: it keeps its id, rules and data, hidden (a dimension's attribute cube goes with it), and no name reaches it. A cube is refused while another cube's rules or another model's link read it; a dimension while a cube uses it or a rule or link names it. Reverting the commit brings it back as it was. `delete_attribute` marks the attribute's declaration `"deleted": true`: it stays declared, so every attribute keeps its id, but no name reaches it; its values are cleared in the sandbox (`cells_cleared`), and it is refused while a rule, subset, the dimension's display alias or another model's link uses it. **Links** change through MCP too: `save_link` adds a link, or replaces the one of that name (the server checks the source model, cube, pins and mapped dimensions and attributes, and refuses links that would read in a circle); it is filled once committed, so in the sandbox it reads empty. `delete_link` gives the link `"deleted": true`: its cube keeps its id, hidden, and is filled no more; it is refused while rules read the link. Reverting either commit undoes it. The rest of this section is about editing the file.

Edit `model.json` and compile again into the same engine directory, with the server stopped. When the change only adds, every commit is kept:
- New elements, anywhere in an outline, including under existing totals.
- New totals over existing elements, as long as such a total is not itself placed under an existing total (that would change the existing total).
- New dimensions, hierarchies, attributes and cubes, with their data files.
- Rules added, changed, moved or deleted, provided no rule comes to calculate a cell that holds a committed input. The error lists those cells; clear them with `write_cells`, commit, and compile again.
- Subsets, descriptions, units, aliases and settings.

Compiling this way keeps every element, dimension and cube at its id, and adds new ones after, so the committed data and history stay valid. Existing cubes keep the engine directory's data: their files in `data/` are not loaded again, and neither are attribute values the document gives for existing elements (the report warns about both). Change those values with `write_cells` or `niisa load`. New cubes load their data files, and attribute values for new elements or new attributes are added.

Anything else is refused with a `StructureError` that lists each change: a removed or renamed element, dimension, hierarchy, attribute or cube; a child moved or reweighted; an existing element placed under an existing total; a leaf becoming a total; a changed element type, attribute kind or type, or cube dimensions, type dimensions or default type. Make those changes through MCP with the structure tools, in a sandbox ([sandboxes.md](sandboxes.md)), or write the model out as it is now and start over:

```bash
niisa model MODEL_DIR/engine --out NEW_DIR   # current model.json (with committed subsets, rules and labels) and every cube's inputs in data/
# edit NEW_DIR/model.json, then:
niisa compile NEW_DIR
```

`niisa model` writes attribute values to `data/<Dimension>.attributes.csv` and takes them out of the document, so they are read from one place. Saved subsets, rules and labels committed through MCP go into the document as they were given. When you compile a document back into the engine directory, it replaces the one the directory keeps: changes committed before then are taken to be in it, so start from `niisa model`'s output, or a rule you leave out is dropped. Elements, dimensions and cubes added through MCP must be in it too; leaving one out is a removal, and refused. `niisa compile MODEL_DIR --discard-commits` still deletes the commits outright.

## Format 0

Documents without `"format"` are format 0, the syntax before format 1. They still compile, with a warning. Format 0 differs in four ways:
- **Levels:** written `at leaf_only`, `at all_levels` and `at totals_only`.
- **Division:** written `safe_div(a, b)`; `/` is refused.
- **Rules:** strings only, with no subsets in targets, and every comma and the first colon in a reference split it, whatever the names.
- **Leniency:** unknown keys are ignored, and element attributes that no declaration covers are kept as free-form metadata.

`niisa upgrade MODEL_DIR` rewrites a format 0 document as format 1 and keeps the original as `model.format0.json`. It declares free-form attributes and refuses keys format 1 does not know.
