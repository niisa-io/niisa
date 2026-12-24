# Brief: FY2027 group P&L budget with FX

You are the planning analyst for a small group with three operating entities:

| Entity | Country | Currency |
|---|---|---|
| AU Pty Ltd | Australia | AUD |
| UK Ltd | United Kingdom | GBP |
| US Inc | United States | USD |

The group reports in AUD. All three roll up to "Group".

Build a planning model in niisa that holds:

- **Time:** FY2027, monthly (Jul-26 to Jun-27), with quarters and a full year.
- **Versions:** Actual and Budget.
- **Accounts:** a simple P&L: Revenue (Product Sales, Services), Cost of Sales, Gross Profit, Operating Expenses (Salaries, Rent, Marketing, Other Opex), EBITDA, Depreciation, EBIT. Costs should reduce profit.
- **Currency:** each entity enters its budget in local currency; the model shows every entity, and the Group total, in AUD as well.
- **FX rates:** monthly budget rates to AUD (for example GBP 1.95, USD 1.52, AUD 1.00; vary them a little by month).

Then plan through MCP:

1. Load the FX rates.
2. Enter a FY2027 Budget for each entity in local currency. Pick plausible numbers: AU about AUD 12m revenue, UK about GBP 4m, US about USD 6m, with sensible margins. Use spreads where they help (for example a full-year Rent figure spread evenly across months).
3. Commit it, then read back Group EBIT in AUD by quarter and check it makes sense.
4. Make one change as a "what if" (US revenue +10%) in a sandbox, show the diff and its effect on Group EBIT in AUD, then discard it.
