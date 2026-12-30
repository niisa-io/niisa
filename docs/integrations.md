# Connecting agents

Every recipe here connects over MCP with the same command, the one `niisa mcp-config` writes:

```text
niisa connect --start FOLDER
```

It starts one shared server for the models folder if none runs, and connects the session to it, so every agent and client sees the same models. Set up the folder first with `niisa init` (`~/.local/niisa/models`, with the sample model Hockey Stick). With no FOLDER, `niisa connect --start` uses that default folder and sets it up on first use; that is what the MCP Registry entry runs (`uvx niisa connect --start`). `niisa` with no command does the same when a client starts it with its input a pipe; in a terminal it prints the usage text.

The stdio transport is MCP's own: one JSON-RPC message per line each way, on the command's standard input and output. [plain_client.py](../examples/integrations/plain_client.py) shows it in about 50 lines, for scripts, tests and clients with no recipe here.

Each recipe is run as a test (`tests/test_integrations.py`): it asks the sample model for Group revenue in FY26, Actual, in AUD, and checks the answer, 13,157,095.27. The tests that start a real agent cost money, so they run only with `NIISA_LIVE_AGENTS=1`.

| Client | Recipe | Tested |
|---|---|---|
| Claude Code | `niisa mcp-config claude-code` | live test with `claude -p` |
| Claude Desktop | `niisa mcp-config claude-desktop` | the configuration it writes (tests/test_getting_started.py) |
| Cursor | `niisa mcp-config cursor` | the configuration it writes |
| Gemini CLI | the entry `niisa mcp-config json` prints, in `~/.gemini/settings.json` | connected and used by hand; no automated test |
| OpenAI Agents SDK | [examples/integrations/openai_agents.py](../examples/integrations/openai_agents.py) | live test, with `OPENAI_API_KEY` |
| LangGraph | [examples/integrations/langgraph_agent.py](../examples/integrations/langgraph_agent.py) | live test, with `OPENAI_API_KEY` |
| Plain Python, no agent | [examples/integrations/plain_client.py](../examples/integrations/plain_client.py): Python 3 with the standard library only (Debian or Ubuntu: `sudo apt install python3`), no API key | lists the tools and calls one |
| Any other MCP client | the entry `niisa mcp-config json` prints | |

Over HTTP, for agents in containers, on other machines, or in tools that take a URL ([Over HTTP](#over-http)):

| Client | Recipe | Tested |
|---|---|---|
| Claude Code | `claude mcp add --transport http` | answered from the sample model with a planner's token |
| Cursor | `url` and `headers` in `mcp.json` | not run: Cursor's documented entry |
| OpenAI Agents SDK | the same example, with `NIISA_URL` | connects, lists tools and calls them; a bad token refused (openai-agents 0.27) |
| LangGraph | the same example, with `NIISA_URL` | connects, lists tools and calls them (langchain-mcp-adapters 0.3) |
| n8n | the MCP Client Tool node | the MCP TypeScript SDK the node is built on (1.32), with the node's settings: connects, lists the tools, reads FY26 Group revenue (13,157,095.27); a bad or missing token refused. n8n itself not run |

## Claude Code

```bash
niisa mcp-config claude-code      # prints: claude mcp add --scope user niisa -- /path/to/niisa connect --start FOLDER
```

Run the command it prints, then ask Claude Code about your models. To try it without changing your settings, write the entry to a file and pass it for one session:

```bash
niisa mcp-config json > niisa-mcp.json
claude -p "What was Group revenue in FY26 in the Hockey Stick model?" --mcp-config niisa-mcp.json --allowedTools mcp__niisa
```

## Claude Desktop and Cursor

```bash
niisa mcp-config claude-desktop   # or cursor
```

It adds niisa to the client's configuration file, keeps the old file as a `.bak` copy, and leaves the other servers there alone. Restart the client.

## Gemini CLI

Put the entry `niisa mcp-config json` prints under `mcpServers` in `~/.gemini/settings.json`, then restart Gemini:

```json
{"mcpServers": {"niisa": {"command": "/path/to/niisa", "args": ["connect", "--start", "/home/you/.local/niisa/models"]}}}
```

Give the full path to `niisa`: a client started outside a terminal may not have its folder on the path. Gemini then shares the server other clients use, with the same models and sandboxes.

## OpenAI Agents SDK

```bash
pip install openai-agents                  # Python 3.10 or later
OPENAI_API_KEY=... python examples/integrations/openai_agents.py "What was Group revenue in FY26, Actual, in AUD?"
```

The agent gets niisa through `MCPServerStdio` with the command above; `MODEL` picks the model.

## LangGraph

```bash
pip install langchain langchain-mcp-adapters langchain-openai     # Python 3.10 or later
OPENAI_API_KEY=... python examples/integrations/langgraph_agent.py "What was Group revenue in FY26, Actual, in AUD?"
```

`MultiServerMCPClient` turns niisa's tools into LangChain tools, and `create_agent` builds the agent (a LangGraph graph).

## Over HTTP

A client that runs on the same machine as niisa should use the recipes above. HTTP is for agents in a container, on another machine, or in a tool that takes a URL instead of a command (n8n and other workflow tools). The server side is in [running.md, MCP over HTTP](running.md#mcp-over-http).

**1. Start the server with HTTP on.** `niisa init` has made the access store, with you as server admin:

```bash
niisa start ~/.local/niisa/models --http 127.0.0.1:8770
```

**2. Make a principal and a token for each agent.** The principal gets a role, and the role gets rights on the models it needs ([access.md](access.md)). Write it to a file that only you can read, rather than to the screen:

```bash
niisa principal planner --role planners --kind agent --models ~/.local/niisa/models
niisa grant planners "Hockey Stick" write --models ~/.local/niisa/models
niisa token create --principal planner --expires 30d --file ~/.niisa-planner.token --models ~/.local/niisa/models
```

**3. Point the client at `http://127.0.0.1:8770/mcp`,** with the header `Authorization: Bearer <token>`. Each client keeps the token in its own settings, so treat those files as secrets. Revoke a token with `niisa token revoke ID`, or the Revoke button on the Explorer's Access tab; the client is refused from its next call.

### Claude Code

```bash
claude mcp add --transport http niisa http://127.0.0.1:8770/mcp \
  --header "Authorization: Bearer $(cat ~/.niisa-planner.token)"
```

### Cursor

In `~/.cursor/mcp.json` (or `.cursor/mcp.json` in a project):

```json
{"mcpServers": {"niisa": {"url": "http://127.0.0.1:8770/mcp", "headers": {"Authorization": "Bearer niisa_pat_..."}}}}
```

### Claude Desktop

Claude Desktop's custom connectors need a public HTTPS address with OAuth sign-in, which niisa does not offer; use `niisa mcp-config claude-desktop` (above) on the same machine.

### OpenAI Agents SDK and LangGraph

The examples above take the server's address and a token file instead of the command:

```bash
NIISA_URL=http://127.0.0.1:8770/mcp NIISA_TOKEN_FILE=~/.niisa-planner.token \
  OPENAI_API_KEY=... python examples/integrations/openai_agents.py "What was Group revenue in FY26, Actual, in AUD?"
```

The Agents SDK connects with `MCPServerStreamableHttp`, LangGraph with `"transport": "streamable_http"`; both send the token as an `Authorization` header.

### n8n

Add an **AI Agent** node, and give it an **MCP Client Tool** with:

| Setting | Value |
|---|---|
| Endpoint | `http://127.0.0.1:8770/mcp` |
| Server Transport | HTTP Streamable |
| Authentication | Bearer Auth, with a credential holding the token |
| Tools to Include | All, or Selected: the tools this workflow needs |

That works when n8n runs on the same machine as niisa (`npx n8n`). When n8n runs in Docker, `127.0.0.1` inside its container is the container itself, so:

- **On Linux,** run n8n with `--network host`, and the endpoint above works.
- **Otherwise,** niisa must listen on an address the container can reach, and then it needs TLS: `niisa start FOLDER --http 0.0.0.0:8770 --tls-cert cert.pem --tls-key key.pem`, with the endpoint `https://host.docker.internal:8770/mcp`. For a certificate n8n does not already trust, start n8n with `NODE_EXTRA_CA_CERTS` pointing at the certificate (or the authority that signed it).

### Another machine

On another machine, niisa needs TLS, as for n8n in Docker: give `--http` the address to listen on and `--tls-cert`/`--tls-key` a certificate for the name the agents use. Keep the port off the internet, or put it behind a firewall or VPN; each agent still needs its own token. The trust model is in [SECURITY.md](../SECURITY.md).

## Scripts, pipelines and other tools

A tool that does not speak MCP, such as a Python script, a scheduled load, a workflow tool's HTTP node or a custom app, calls the same tools over the REST API on the same `--http` server: `POST /v1/tools/{tool}` with the tool's arguments as the JSON body and `Authorization: Bearer <token>`. Give each tool a token of its own, narrowed to the models it needs and to read only where it only reads. Reporting and BI tools, spreadsheets and templates read a cube as a flat table, JSON or CSV, from `GET /v1/models/{model}/cubes/{cube}/table`. Details, the error statuses, the OpenAPI description and the Python client: [REST API](rest-api.md).

## Many agents

Every agent in a swarm uses the same entry and shares one server: [Many agents at once](swarms.md).
