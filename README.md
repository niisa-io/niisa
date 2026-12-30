# niisa

**niisa is an open-source, in-memory multidimensional (MOLAP) planning engine built for AI agents.** Agents build models, write plan data in sandboxes and read consolidated results through MCP. Every tool is typed, every answer is JSON, and every error says how to fix the request.

It has what planning engines have long had: sparse in-memory cubes, hierarchical dimensions, real-time consolidation, rules and write-back. Finance planning comes first: budgets, forecasts, P&L and driver-based models.

**Agents execute; people direct.** niisa is built for agents first. It has no grid for people to type numbers into: data entry is the agents' work, and the Explorer is for watching and checking it. People work at the executive level: they set the strategy, the targets and the assumptions to test, and they approve the plan. Agents do the work: they build the models, load the data, run the scenarios and write the numbers, each change in a sandbox that a person can review before it counts.

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE) <a href="https://serverdex.io/server/io-github-niisa-io-niisa?utm_source=report-badge"><img src="https://serverdex.io/server/io-github-niisa-io-niisa/report-badge.svg" alt="niisa — Serverdex Report Card A" height="22"></a>

> **Early release (0.x).** niisa 0.2 is early software: until 1.0 it may change incompatibly, lose data or calculate wrongly. Check its outputs independently before relying on them for financial reporting, budgeting, tax or any other decision. niisa is provided under its licence without warranty (AGPL-3.0, sections 15 and 16). Nothing in this README or the documentation excludes or limits any right or liability that cannot lawfully be excluded or limited.
>
> **Outside code contributions are not accepted yet:** please don't open pull requests. Bug reports and ideas are welcome in [issues](https://github.com/niisa-io/niisa/issues) and [Discussions](https://github.com/niisa-io/niisa/discussions) ([CONTRIBUTING.md](CONTRIBUTING.md)).

---

## Why niisa

Agents are good at reasoning about plans and bad at keeping large, consistent, multidimensional numbers in their heads. niisa is where those numbers live.

- **Built for swarms.** Many agents plan one model at once, each in its own sandbox; where two agents change one cell, both values are listed for review rather than one overwriting the other, and managers review before they commit ([many agents at once](docs/swarms.md)).
- **Agent-first.** MCP is the main interface. The `guide` tool teaches an agent niisa on first connect, `describe_model` tells it what is there; answers are bounded; errors give the valid options.
- **Real-time consolidation.** Write a leaf and the totals and rule results that depend on it are recalculated for the next read. No batch recalculation.
- **Safe to let loose.** Agents work in sandboxes and commit; every commit is a version you can diff, explain and revert. Committed work survives a crash of the server process.
- **One binary.** A single program, no database to run. Laptop or server.

## Quick start

### 1. Install

On macOS (Apple silicon or Intel) or Linux (x86-64 or Arm), pick one:

```bash
curl -fsSL https://raw.githubusercontent.com/niisa-io/niisa/main/packaging/install.sh | sh   # into ~/.local/bin
brew install niisa-io/niisa/niisa                    # Homebrew
uvx niisa --version                                  # or: pip install niisa
```

The script downloads the release archive for your machine, checks it against the release's `SHA256SUMS` and installs `niisa` in `~/.local/bin`. On a Mac, install with one of these rather than a browser download: the binary is not signed, and macOS refuses an unsigned file fetched in a browser. Each release's files, the Docker image included, are on the [releases page](https://github.com/niisa-io/niisa/releases). There is no Windows build: use the Docker image or WSL.

**Or build from source.** You need git, a C compiler and linker (Debian or Ubuntu: `sudo apt install build-essential`; macOS: `xcode-select --install`) and a Rust toolchain (stable, from [rustup](https://rustup.rs)). The build takes 5 to 10 minutes:

```bash
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y   # Rust, if you don't have it
source "$HOME/.cargo/env"                  # or open a new terminal
git clone https://github.com/niisa-io/niisa.git && cd niisa
cargo install --path engine --locked       # installs niisa in ~/.cargo/bin, which rustup puts on your PATH
niisa --version
```

### 2. Set up the models folder

```bash
niisa init        # ~/.local/niisa/models, with the sample model Hockey Stick
```

The sample is **Hockey Stick Outfitters** ([examples/hockey-stick](examples/hockey-stick/)): an outdoor gear company with three entities in AUD, GBP and USD, a sales cube, a P&L and FX rates, and Actual, Budget and Forecast. Five months into the year it is 11% under a Budget that still expects a strong second half.

### 3. Connect your agent

```bash
niisa mcp-config claude-desktop    # or claude-code, cursor; json prints the entry
```

`mcp-config` adds niisa to the client's MCP configuration, keeping a backup of the old file. The entry runs `niisa connect --start FOLDER`: the first session starts one shared server for the folder in the background, and every session after it connects to the same server, so all of them see the same models. For another MCP client, add a server with that command:

```json
{
  "mcpServers": {
    "niisa": {
      "command": "/path/to/niisa",
      "args": ["connect", "--start", "/home/you/.local/niisa/models"]
    }
  }
}
```

For the OpenAI Agents SDK, LangGraph, plain Python with no agent, and others, see [connecting agents](docs/integrations.md).

### 4. Give it a task

Ask your agent, for example: *"In the Hockey Stick model, forecast December to June in a sandbox, explain your assumptions, then commit."*

To watch, open the Niisa Explorer: `niisa ui ~/.local/niisa/models --models --open`. It is read-only: browse cubes, pivot, drill down and explain any cell ([docs/ui.md](docs/ui.md)). The server logs what it does as JSON lines in the folder's `logs/niisa.log` ([server log](docs/logging.md)).

## How an agent works with niisa

```text
describe_model                                     -> cubes, dimensions, rules, defaults
create_sandbox  name: forecast                     -> a private copy to plan in
copy_slice / write_cells (with a spread)           -> numbers in; totals and rules follow
read_slice / explain_cell                          -> check the result and where it came from
diff_sandbox                                       -> what changed
commit_sandbox                                     -> a new version of the model
```

Models are built through MCP too: `create_model`, `add_dimension`, `load_dimension`, `add_cube`, `save_rule` and `load_data`, in a sandbox, then commit. [AGENTS.md](AGENTS.md) is the guide for agents; [docs/tools.md](docs/tools.md) lists every tool. A model can also be written as a `model.json` file plus data files ([model format](docs/model-format.md)) and compiled with `niisa compile`.

### What niisa teaches, and what your agent brings

niisa teaches an agent how to use niisa. The built-in `guide` tool covers designing a model, writing rules, loading data, keeping calls cheap and running several agents on one model. It does not teach planning judgement: which forecast method to use, how to treat seasonality, which drivers matter, or whether an assumption is reasonable. That comes from your agent's model and from the instructions or skills you give it. Say in the task which method you want and ask for the assumptions, and have a person review the plan before anyone relies on it.

## Many agents at once

A controller splits the work (by entity, region or product), workers each plan their slice in a named sandbox, and a manager reviews each sandbox and commits it. Every agent connects to the same server through the same MCP entry, and niisa keeps their numbers consistent. Your runner starts the agents; niisa never calls a model. [docs/swarms.md](docs/swarms.md) shows how, with a worked example on the sample model.

## Limits today

The full list, with measured times, is in [docs/limits.md](docs/limits.md).

- **In memory, on one machine.** About 16 bytes a stored cell (a billion cells in under 16 GB); the machine's memory bounds model size. One server per models folder.
- **Restarts take minutes at size** (124 s at a billion cells), and **an open sandbox whose model changed structure since it opened comes back refreshed onto the model as it is now** (others come back as they were). Committed work survives any stop of the server process, including a crash; commit what you want to keep ([sandboxes](docs/sandboxes.md)).
- **Structure changes on a big model are slow:** deleting an element that holds data takes minutes at 87 million cells. Settle the design before agents work in it.
- **Rights reach models, cubes, dimensions, attributes, elements and cells.** Principals, roles and tokens decide who may read or write each model and cube; inside a model, grants and rights rules limit dimensions, attributes, elements and cells ([who may do what](docs/access.md), [rights for agents](engine/src/guide/rights.md)). They protect what agents see and change through niisa. Anyone with shell access to the models folder can read it directly: [SECURITY.md](SECURITY.md).
- **Over the network, bearer tokens only.** MCP over HTTP needs a token on every request and TLS on any address but 127.0.0.1 ([running.md](docs/running.md#mcp-over-http)); there is no sign-in (OAuth).
- **History reaches back 90 days**, and **every call has a work budget** (300 s by default): a call over it is refused and changes nothing.
- **No encryption at rest.**

## Interfaces

| Interface | Use it for |
|---|---|
| **MCP server** (`niisa serve DIR`; over HTTP with `--http`) | Agents: Claude, Claude Code, and any MCP-compatible client |
| **REST API** (with `--http`: `POST /v1/tools/{tool}`, OpenAPI at `/v1/openapi.json`) and a one-file Python client | Scripts, data pipelines and integration tools that do not speak MCP ([rest-api.md](docs/rest-api.md)) |
| **CLI** (`niisa --help`) | Setting up (`init`, `mcp-config`), compiling, checking and dumping models |
| **Niisa Explorer** (`niisa ui FOLDER --models --open`) | People: browse cubes, rules and dimensions, pivot and drill down, explain any cell (read-only; [docs/ui.md](docs/ui.md)) |
| **Niisa Control** (`niisa control`) | People: the server's own page on 127.0.0.1:8764, there even when the server is not: status, Start, Stop, Restart, logs, start-up options ([docs/control.md](docs/control.md)) |

## Core concepts

| Concept | Meaning |
|---|---|
| **Dimension** | A hierarchy of elements, such as Account, Period, Entity, or Version |
| **Element** | A member of a dimension: a leaf (input) or a consolidation (computed total) |
| **Cube** | A set of cells addressed by one element from each of its dimensions |
| **Cell** | A single value at a cube coordinate |
| **Rule** | A formula that derives cell values, such as `Gross Margin = Revenue - COGS` |
| **Consolidation** | Automatic, weighted roll-up of leaf values through hierarchies |

## Documentation

- [`AGENTS.md`](AGENTS.md): how agents should build, test, and use niisa
- [`docs/README.md`](docs/README.md): everything niisa does and where each part is documented
- [`llms.txt`](llms.txt): a short index for agents

## Status

niisa is an early release (see the note at the top). APIs may change before 1.0. Feedback and issues from agent builders are especially welcome.

## Contributing

Outside contributions are not accepted yet: please don't open pull requests. Bug reports, rough edges and ideas are welcome in issues and Discussions. See [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Open stays open

**No open feature will become paid.** What is released open stays open, in every later version.

Anything that results, security, durability or audit depend on is open, always: the engine and its rules, sandboxes and commits, the version history, identity, tokens and roles, and the Explorer. [`features.toml`](features.toml) lists every tool, command and setting with its tier, and a test keeps it in step with the code.

Commercial licensing enquiries: [niisa.information@gmail.com](mailto:niisa.information@gmail.com).

## License

niisa is licensed under the GNU Affero General Public License v3.0 only ([`LICENSE`](LICENSE)). You can use, change and share it; if you change niisa and let others use it over a network, you offer them your changed source under the same licence.

The examples and sample models in [`examples/`](examples/), the tool schemas in [`engine/src/tools.json`](engine/src/tools.json) and the agent guide in [`engine/src/guide/`](engine/src/guide/) are under the Apache License 2.0 ([`examples/LICENSE`](examples/LICENSE)). Anything niisa publishes for use inside your own code, such as a client library or an API description, is under Apache 2.0 too. See [`NOTICE`](NOTICE).

### What the AGPL means for you

- **Using niisa as it is creates no obligation.** Run it unmodified, for your company or for yourself, and there is no source to publish and nothing to pay.
- **Your agents, programs and skills are yours.** Agents and programs that talk to niisa over MCP or HTTP are separate programs; the AGPL does not cover them. Skills, prompts and instructions you write for your agents are yours too, under any licence you choose, including when they describe how to use niisa or copy from the agent guide or the examples (which are Apache 2.0 for that reason).
- **Your models and data are yours.** The models, rules, data and results you build and keep in niisa are not covered by niisa's licence.
- **The obligation starts when you change niisa itself** and let others use your changed version over a network: you then offer them its source under the AGPL.

"niisa" is a trademark of the niisa project. Neither licence grants rights to use the name or logo ([`TRADEMARKS.md`](TRADEMARKS.md)).
