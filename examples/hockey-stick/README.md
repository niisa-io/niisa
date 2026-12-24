# Hockey Stick Outfitters

*Gear for the plan, not the trip.* The sample model that `niisa init` installs, as the model **Hockey Stick**.

An outdoor gear company with three entities (Australia in AUD, the UK in GBP, the US in USD), reporting in AUD, with a July to June financial year. It sells 12 products through Retail, Online and Wholesale.

| Cube | What it holds |
|---|---|
| **Sales** | Units and Price by entity, product, channel and month. Revenue = Units × Price; COGS = Units × the product's Unit Cost, in local currency; Gross Margin = Revenue − COGS. At totals, Price is the average price (Revenue ÷ Units). |
| **PnL** | About 15 accounts to Net Profit. Revenue and COGS come from Sales; opex is entered; Tax = max(0, EBIT − Interest) × the entity's Tax Rate. Each entity's amounts are in its own currency (Currency: AUD, GBP, USD, no total); AUD is calculated for the UK and US at the month's average rate, and Group is in AUD only. For any figure in AUD, read Currency AUD (the default). |
| **FX** | Monthly average and closing rates to AUD, for each version. |

**Versions.** Actual holds FY26 and July to November FY27 (closed through Nov-26). Budget holds FY27, with a hockey stick in the second half: new launches and steeper growth. Forecast holds the actual months and is empty from December to June.

**The story.** Five months into FY27 the company is about 11% under Budget, and the Budget still expects a back half 44% up on last year. Forecasting December to June means deciding how much of that to believe. That is a good first task for an agent.

`model.json` and `data/` are the model. `generate.py` makes the starting data (seeded, so the same every run); [docs/sample-company.md](../../docs/sample-company.md) describes every dimension, attribute and rule.
