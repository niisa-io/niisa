# The sample company (Release 1)

**Status: approved by the user, Dec 9, 2026.** The user chose: Hockey Stick Outfitters, a product company; a P&L, a sales driver cube and FX; Actual, Budget and Forecast; built by an agent through MCP from this spec, then reviewed by the user in the Explorer. Everything else below is a proposal, and the names are placeholders.

It is what `niisa init` installs and what the Release 1 gate's fresh agent forecasts with, so it must be small enough to read in one `describe_model`, complete enough to plan in, and free of internal material: none of the user's own models, no other vendor's name.

## The company

**Hockey Stick Outfitters** (the user, Dec 9): *gear for the plan, not the trip.* Makes and sells outdoor gear in three countries, through three channels, every product named after a planning habit: cheeky and thought-provoking, never offensive. Financial year July to June, reported in AUD.

| Entity | Country | Currency |
|---|---|---|
| Hockey Stick AU | Australia | AUD (the reporting currency) |
| Hockey Stick UK | United Kingdom | GBP |
| Hockey Stick US | United States | USD |

Under a total **Group**.

## Dimensions

- **Entity**: the three above, under Group; attributes Currency and Country.
- **Product**: 12 products in 3 categories, 4 each; attributes Unit Cost (AUD), Launch Month and Description (the joke, one line). About 12 is enough for spreading and drill-down to matter, and few enough to read.

  | Tents | Packs | Apparel |
  |---|---|---|
  | Stretch Target 2P | Run Rate 30L | Variance Poncho |
  | Hockey Stick Dome | Sandbagger 65L (holds more than it admits) | Headwind Shell |
  | Base Case Bivvy | Rounding Error Daypack | Tailwind Fleece |
  | Blue Sky Pavilion | Carry Forward Duffel | Plug Number Beanie |
- **Channel**: Retail, Online, Wholesale, under All Channels.
- **Account**: the P&L (below).
- **Time**: FY26 and FY27 by quarter and month (Jul-25 to Jun-27). `closed_through` = Nov-26: FY26 and Jul to Nov FY27 are actual.
- **Version**: Actual, Budget, Forecast.
- **Currency**: AUD, GBP, USD, flat: currencies never add up, so there is no total (the user, Dec 11). AUD, the reporting currency, is the default.

## Attributes (the user, Dec 9: every dimension has a name, a short name and a code, plus what FX and planning need)

**Naming in every dimension.** The element's name is its readable full name (`Stretch Target 2P`, `Jul-26`, `Hockey Stick UK`), because agents read and write names and every answer shows them. Each element also has a **Code**, an alias accepted wherever the name is (short and stable, as a ledger or ERP would have it: `HS-UK`, `T-ST2P`, `2026-07`), and a **Short Name**, a text label (`ST 2P`, `Jul`, `UK`). Short Name is text, not an alias, because aliases must be unique in a dimension and month labels repeat (`Jul` in FY26 and FY27). Totals have all three too (`Group`, `GRP`, `Group`).

| Dimension | Attributes beyond Code and Short Name |
|---|---|
| **Entity** | Currency (text: AUD, GBP, USD; FX reads it), Country, Country Code (ISO), Hemisphere (South, North: the seasonality), Tax Rate (numeric, fixed(4); the Tax line's rule), Opened (date) |
| **Product** | Category (text), Unit Cost (numeric, AUD; COGS reads it), List Price (numeric, AUD; the Budget's starting price), Launch Month (text, a Month's name; the products launched in the back half carry the Budget's hockey stick), Status (Core, New, Discontinued), Description (text: the one-line joke) |
| **Channel** | Price Factor (numeric, fixed(4): Retail 1.0000, Online 0.9500, Wholesale 0.6000, applied to List Price), Payment Terms (numeric, days) |
| **Account** | Account Type (Revenue, Cost of Sales, Expense, Below the line, Total), Source (Sales, Input, Rule, Total: where its numbers come from; Tax is Rule), Sign (numeric, +1 or -1: how it adds to Net Profit), Favourable When (Higher, Lower: for variance reading), FX Rate Type (an FX Measure element's name, so a rule can read it as one: Average Rate for every P&L line; Closing Rate reserved for a balance sheet later) |
| **Time** (months) | Prior and Next (text: the month before and after, by name; empty at the ends), Same Month Last Year (text), Start Date and End Date (date), Days (numeric), Period Index (numeric: 1 to 24 across FY26 and FY27, for arithmetic), Month Number (numeric: calendar, Jul = 7), Fiscal Month (numeric: Jul = 1), Fiscal Quarter (text: Q1 to Q4), Fiscal Year (text: FY26, FY27), Calendar Year (numeric) |
| **Time** (quarters, years) | Prior, Next, Start Date, End Date, Days, Fiscal Year |
| **Version** | Version Type (Actual, Plan), FX Version (text: which FX version's rates it translates at; each version reads its own, and the FX cube's Forecast rates hold the actual rates for the closed months, as a finance team would load them), Compare To (text: the version it is read against; Forecast against Budget) |
| **Currency** | Currency Name (text: Australian Dollar...), Symbol (A$, £, US$), ISO Number (numeric) |
| **Sales Measure**, **FX Measure** | Unit (text: AUD, local currency, units, rate), Input (numeric, 1 or 0: entered, or calculated) |

**FX needs two rate types**, so FX Measure holds Average Rate and Closing Rate; the P&L translates at Average Rate (an account's FX Rate Type), and Closing Rate is loaded for every version so a balance sheet can be added later.

Prior, Next and Same Month Last Year are attributes as well as what `prev()` and `next()` give in rules: agents read them in `describe_model` and `search_elements`, and lookups (`Time:attr(Time, "Same Month Last Year")`) make a year-on-year rule one line.

**Model name:** `Hockey Stick` (the user, Dec 9; model names may contain spaces).

## Cubes and rules

- **Sales** (Entity × Product × Channel × Time × Version × Sales Measure): Units and Price are inputs; `Revenue = Units × Price`, `COGS = Units × Product's Unit Cost ÷ the entity's Average Rate` (Unit Cost is in AUD and rates are AUD per unit of local currency, so dividing gives local currency). `Gross Margin = Revenue − COGS` (the user, Dec 9; the same name as the P&L line); at totals `Price = Revenue ÷ Units`, the average price, not a sum of prices (the user, Dec 11), a rule at every level, so totals are right too.
- **PnL** (Entity × Account × Time × Version × Currency; the user, Dec 11). Each entity's amounts are entered in its own currency (Hockey Stick UK in GBP). AUD is calculated only for the entities not in AUD: their own-currency amount × the month's Average Rate (Revenue and COGS translated from Sales, Tax from the entity's own tax); an AUD entity's AUD amounts are its own. Group is in AUD only: two rules leave Group in GBP or USD empty, so the UK's or US's figures are never read as the group's. Revenue and COGS come from Sales by rule (all products and channels); operating expenses, Depreciation and Interest are inputs; `Tax = max(0, EBIT − Interest) × the entity's Tax Rate`, by entity and month, so a loss pays no tax and earns no credit (the user, Dec 9); Gross Margin, EBITDA, EBIT and Net Profit are totals. An earlier design (a Measure dimension, Local and AUD, with a Currency total) was dropped on Dec 11 after an agent read "in AUD" as the Currency element AUD and got the Australian entity alone; in this design that reading is the right one.
- **FX** (Currency × Time × Version × FX Measure): monthly rates to AUD for each version.

**Accounts** (about 15): Revenue, COGS, Gross Margin; Salaries, Marketing, Rent, Freight, IT, Travel, Other Opex, Operating Expenses; EBITDA; Depreciation; EBIT; Interest; Tax; Net Profit.

## Data

- **Actual:** FY26 in full and Jul to Nov FY27: units by product, channel and month with seasonality (southern hemisphere for AU, northern for UK and US), price drift and some noise; opex by account and month; actual FX rates.
- **Budget:** FY27 in full, made the way a finance team would: FY26 actual plus growth by category, set before the year began, **with the hockey stick**: flat first half, steep second half (the product launches and the "back-half recovery").
- **Profit** (the user, Dec 9): FY26 is profitable, EBIT about 8% of revenue. The Budget promises about 17%, more than double the profit, on the hockey stick. Jul to Nov FY27 Actual runs about 8% against a Budget of 13%: revenue lags while the costs, the launch marketing included, are already being spent.
- **The story in the numbers:** Actuals for Jul to Nov FY27 track below Budget, and the gap widens. Some products beat it (Headwind Shell in a wet UK winter), some miss badly (Blue Sky Pavilion). An agent forecasting Dec to Jun has to decide how much of the back-half hockey stick to believe, and say why: the judgement the gate should test.
- **Forecast:** Jul to Nov FY27 equal to Actual; Dec to Jun **left empty**. Filling them is the task a new agent (and the gate) does: "forecast the rest of FY27, bottom up, from actuals and budget". The Forecast's FX rates are loaded for every month (actual rates to Nov, then November's closing rate held flat): rates are an assumption given to the forecaster, not part of the task.

Size: about 7,000 input cells (Sales units and prices, opex, FX rates); it opens in well under a second.

The numbers come from a small seeded generator (Apache 2.0, in `examples/`), so they are the same every time and can be regenerated. The agent loads them with `load_data`, as a real customer would load from their ledger.

## How it is built

1. The user approves this spec (and changes what they like).
2. A fresh agent, given this spec and the public docs only, builds it through MCP in a sandbox: dimensions, cubes, rules, then loads the generator's files, validates and commits. Its transcript is kept: what it found hard is feedback on the docs.
3. The user reviews it in the Explorer: structure, numbers, rule results, a few drill-downs.
4. `niisa model` writes it out as files into `examples/`; `niisa init` ships it in place of today's P&L example; the preview bundle's check for internal names covers it.

## Decided (the user, Dec 9)

- Hockey Stick Outfitters, the 12 products above.
- Entities AU, UK and US (AUD, GBP, USD), reporting in AUD; financial year July to June.
- Channels Retail, Online and Wholesale.
- A simple P&L of about 15 lines (no department dimension).
- The Forecast's open months (Dec to Jun FY27) ship empty: forecasting them is the new agent's first task, and the gate's.

**Approved Dec 9.** Next: the generator (its summary shown to the user first), then a fresh agent builds the model through MCP, then the user reviews it in the Explorer.
