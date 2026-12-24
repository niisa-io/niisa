# niisa

An in-memory planning engine for AI agents (budgets, forecasts, allocations), served over MCP.

This package carries the `niisa` binary for your platform (macOS on Apple silicon and Intel; Linux on x86-64 and Arm), so it runs without a compiler:

```sh
uvx niisa --help
```

or `pip install niisa`, then `niisa --help`. The guide for agents and people is the project's README and AGENTS.md.

As an MCP server, `uvx niisa connect --start` serves the default models folder (`NIISA_MODELS`, else `~/.local/niisa/models`), set up with the sample model on first use.

<!-- mcp-name: io.github.niisa-io/niisa -->
