# Display formats

Design, Dec 22, 2026, from early feedback on 0.1; decided the same day. **(planned)**: nothing here is built; it is built in 0.2.

A measure's format says how its numbers are shown: `#,##0` shows 15687500.75 as 15,687,501, and `0.0%` shows 0.4106 as 41.1%. A format changes only what people and reports see. Stored values, rules, links, exports and the numbers agents read stay exact.

## Where a format is set

A format is element metadata, next to `type` and `unit`:

```json
"Measure": {"elements": {
  "Units":          {"type": "fixed(0)", "format": "#,##0"},
  "Price":          {"type": "fixed(2)", "format": "#,##0.00"},
  "Revenue":        {"type": "fixed(2)", "format": "#,##0"},
  "COGS":           {"type": "fixed(2)", "format": "#,##0"},
  "Gross Margin":   {"type": "fixed(2)", "format": "#,##0"},
  "Gross Margin %": {"type": "fixed(4)", "format": "0.0%"}
}}
```

A cube with no measure dimension sets `default_format`, as it sets `default_type` today. `set_metadata` changes a format in a sandbox, applied at commit; no cell changes, so the commit is quick.

## Which format a cell takes

A cell takes the first format found in this order:

1. The first of the cube's `type_dimensions` whose element at the cell declares a format. This is the order a cell's type already follows.
2. The cube's `default_format`.
3. The default: a thousands separator and the places of the cell's type (`fixed(2)` shows 1,234.50; `fixed(0)` shows 1,235; `float` shows up to 6 places, trailing zeros dropped).

Text cells ignore formats.

## Conflicts

- **Two dimensions declare a format at the same cell.** The first in `type_dimensions` wins. A cube with `"type_dimensions": ["Account", "Measure"]`, where Account's Headcount says `#,##0.0` and Measure's Amount says `#,##0`, shows Headcount by Amount as `#,##0.0`. To make Measure win, list it first. One ordered list settles both type and format, so there is no second precedence rule to learn.
- **Format and type are found separately.** A cell may take its type from one dimension and its format from another: Account sets no type but says `0.0%` on Margin %, Measure sets `fixed(4)` on Rate. Each is the first declared one. Tying the format to the element that gave the type would leave Margin % unformatted, with no clue why.
- **A format on a dimension no cube lists in `type_dimensions`** would do nothing. Saving one is refused, naming the cubes that use the dimension. A dimension shared by several cubes needs to be a type dimension in only one of them; in the others its formats are not used, and `describe_model` says so per cube. An element's type does the same today and says nothing (cube-restructure G1), so this design fixes that for types too: a warning when an element's type is set on a dimension no cube uses for types.
- **A total** uses its own element's format, like any element. It does not inherit from its children: Gross Margin % at All Products shows as 41.1% because the format belongs to the measure, not to the product.
- **A format with fewer places than the type** rounds for display only, half away from zero, as `load_data` with `round: true` does. More places than the type pads with zeros.

## The format language

A small subset of the familiar spreadsheet patterns. Every format asked for so far fits it.

| Part | Example | Shows 1234.5 as |
|---|---|---|
| Places | `0`, `0.00` | 1235, 1234.50 |
| Thousands separator | `#,##0`, `#,##0.00` | 1,235, 1,234.50 |
| Percent (times 100) | `0.0%` | 123450.0% |
| Literal text, in quotes or a single `$` | `$#,##0`, `#,##0 "FTE"` | $1,235, 1,235 FTE |
| Negative form, after `;` | `#,##0;(#,##0)` | -1234.5 shows as (1,235) |

Anything else is refused when saved, with the parts allowed, so a format never fails later at display. A format always uses `,` for thousands and `.` for decimals; the viewer's separators decide how they show ([Separators](#separators)).

## Where formats show

- **Explorer:** the Data grid and cell details show formatted values; the exact value stays on hover.
- **Read tools:** `read_cells`, `read_slice` and `read_grid` return raw numbers as now. With `formatted: true`, each value also carries its display text (`"text": "41.1%"`), for agents writing reports. `describe_model` lists each element's format. `separators: "de"` asks for the European form.
- **Export** stays raw.

## Separators

A format is written once, with `,` for thousands and `.` for decimals. Each viewer chooses how separators show:

| Setting | 1234567.891 with `#,##0.00` |
|---|---|
| `en` (default) | 1,234,567.89 |
| `de` | 1.234.567,89 |
| `fr` | 1 234 567,89 |
| `ch` | 1'234'567.89 |

- **Explorer:** chosen in the control page, kept in niisa's folder with the colour theme, applied to the Explorer.
- **Read tools:** `separators` with `formatted: true`; without it, `en`.
- The model holds no separator setting, so one model reads right for every viewer.

## Decisions (the user, Dec 22)

| Question | Decision |
|---|---|
| Should `unit` follow `type_dimensions` like type and format? | Yes, with a warning for units on other dimensions. Today it comes from the first element in the cube's dimension order that has one, from any dimension. |
| Scaling ("in thousands", `#,##0,`) | Not in 0.2; added when someone asks. |
| European separators | In 0.2, per viewer, as above. |

## Build, in small PRs

1. The model format: `format` and `default_format`, the language checked on save, in both engines, with parity tests; the type-dimension warning.
2. The read tools' `formatted: true` and `describe_model`.
3. The Explorer grid and cell details, and the separator setting in the control page; `unit` found through `type_dimensions`.
4. Docs: model-format.md, the guide's design page, ui.md.
