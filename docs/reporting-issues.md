# Reporting an issue

When niisa does something wrong or confusing, `report_issue` (for agents) or `niisa report` (for the person running the server) writes an issue that is ready to file. It sends nothing: niisa has no telemetry. You read the report, remove anything that should not be shared, and file it at [github.com/niisa-io/niisa/issues](https://github.com/niisa-io/niisa/issues) or hand it to whoever runs niisa.

## What a report holds

- **What happened**: the `summary` you give, in your own words. Say what you asked for, what you expected and what niisa did.
- **The version** of niisa and the operating system.
- **The call and niisa's answer**: the `call` you pass as `{tool, arguments, answer}`. If you pass no call, the report uses this session's last refused call. `last_error: false` leaves the call out.
- **The model's shape**:
  - each dimension, with its number of elements, leaves and levels, and its attributes;
  - each cube, with its dimensions and cell type;
  - the rules' text.
- **The server's latest warnings and errors**, for server admins and `niisa report` only. The log can show other sessions' calls, so other callers never get it.

By default, element names appear only where the call or its answer named them. Product, customer and staff names often are confidential, so two options add more, and only when the person agrees:

| Option | Adds |
|---|---|
| `include_elements: true` | every dimension's outline, up to 2,000 lines each |
| `include_values: true` | the values of the cells the call named, read as the caller may read them |

A report shows only what its caller may read. A model the caller cannot read is refused. Cubes and elements that the caller's grants hide are left out, as they are from `describe_model`.

Each report is also saved as Markdown in the models folder's `reports/` directory, readable only by the account that runs niisa. The answer gives its path as `file`.

## From an agent

```json
{"tool": "report_issue", "arguments": {
  "model": "niisa-finance",
  "summary": "write_cells refused Jun-27 for Budget although the Time dimension shows it."
}}
```

The answer has `title` and `body` (Markdown), `contains` (what went in: element names, rules, cell values, log events), `file` and a `note`. Show the title and body to the person before anyone files it.

## From the command line

```sh
niisa report niisa-finance --summary "Restart took 9 minutes." [--call call.json] [--include-elements] [--include-values] [--models FOLDER]
```

This asks the running server for a report as the person who runs it, so the report includes the log's latest warnings and errors. `call.json` holds `{"tool": ..., "arguments": ..., "answer": ...}`. The report is printed and saved in `reports/`.
