# niisa preview: install and connect

niisa is an in-memory planning engine (cubes, dimensions with hierarchies, rules, sandboxes) that agents use through MCP. This preview runs as a container on macOS, Windows or Linux.

If you are an agent installing this for someone: follow the steps in order, run the commands yourself, and stop to ask before anything this guide does not cover.

## What you need

- Docker: Docker Desktop (macOS, Windows), OrbStack (macOS) or Docker Engine (Linux), running.
- Memory: niisa holds its cubes in memory and refuses work that would take it past the container's limit. The sample model needs very little; give Docker at least 4 GB for models with millions of cells (Docker Desktop: Settings > Resources).
- An MCP client: Claude Desktop, Claude Code, Gemini CLI or any other.

## Install

From the unpacked bundle:

- macOS or Linux: `sh install.sh`
- Windows (PowerShell): `powershell -ExecutionPolicy Bypass -File install.ps1`

The script loads the image for this machine (`niisa-docker-amd64.tar.gz` or `niisa-docker-arm64.tar.gz`), starts a container named `niisa` that restarts with Docker, and prints the client settings below. Models live in the Docker volume `niisa-data`; the first start puts the sample model there (Hockey Stick Outfitters, a gear company with three entities in three currencies, Actual, Budget and an empty Forecast: the model `Hockey Stick`). Running the script again updates niisa and keeps the models.

By hand, the same steps are:

```sh
docker load -i niisa-docker-arm64.tar.gz      # or -amd64, matching `docker version --format '{{.Server.Arch}}'`
docker run -d --init --name niisa --restart unless-stopped -p 127.0.0.1:8765:8765 -v niisa-data:/data niisa:latest
docker exec niisa niisa connect /tmp/niisa.sock --probe   # exit code 0 once it is ready
```

## Connect an MCP client

Every client runs the same command. It passes the session to the server in the container, so several sessions and clients share the same models at once:

```sh
docker exec -i niisa niisa connect /tmp/niisa.sock --wait 120
```

- **Claude Code:** `claude mcp add niisa -- docker exec -i niisa niisa connect /tmp/niisa.sock --wait 120`
- **Claude Desktop:** Settings > Developer > Edit Config, add the entry below to `claude_desktop_config.json`, then quit and reopen Desktop. On macOS use the full path of docker (`which docker`, for example `/usr/local/bin/docker`), since Desktop does not search your shell's PATH.
- **Gemini CLI:** the same entry in `~/.gemini/settings.json` (Windows: `%USERPROFILE%\.gemini\settings.json`).

```json
{
  "mcpServers": {
    "niisa": {
      "command": "docker",
      "args": ["exec", "-i", "niisa", "niisa", "connect", "/tmp/niisa.sock", "--wait", "120"]
    }
  }
}
```

Check it works: ask the agent to call `describe_model`. It lists the models; `describe_model` with `model: "Hockey Stick"` describes the sample.

## Look at a model in your browser

niisa also serves Niisa Explorer for people, beside the MCP server and on the same models: cubes with their rules, dimensions as outlines, a pivot grid (pick rows, columns and filters; click a row to open it, a value to see why it has it), and element search. It changes a model only when you import a file (a CSV of cells or elements, or a model package, each with a dry run first) or reload the models from disk; everything else in it is read-only. Get its link (it carries an access token) and open it:

```sh
docker exec niisa cat /data/ui.url        # http://127.0.0.1:8765/?token=...
```

The port is reachable from this computer only. The link changes when the container restarts; run the command again. If you are an agent: give the person this link; it changes nothing unless the person imports a file or reloads, so it is safe to open while you work.

## Using it

- [USING.md](USING.md) is the guide for agents: the tools, the recommended workflow (plan in a sandbox, review with `diff_sandbox`, then commit), building models through MCP, and errors.
- [docs/tools.md](docs/tools.md) lists every tool and its arguments; [docs/model-format.md](docs/model-format.md) is the model document format; [docs/loading.md](docs/loading.md) covers bulk loading; [docs/sandboxes.md](docs/sandboxes.md) how sandboxes work.
- [examples/hockey-stick/README.md](examples/hockey-stick/README.md) describes the sample model and a first task for an agent: forecast December to June.

New models: `create_model` makes an empty one, then dimensions, cubes and rules are added in a sandbox and committed. Nothing in the base changes until a commit, and a commit can be reverted.

### Loading files

`load_data` reads files (CSV or Parquet) only from the container's import folder, `/data/import`. Copy a file in first:

```sh
docker cp sales.csv niisa:/data/import/
```

## Look after your models

- **Logs:** `docker logs niisa`, and each model's log in the container at `/data/models/<folder>/engine/logs/niisa.log`.
- **Back up:** `docker cp niisa:/data ./niisa-backup` copies every model (commits included). To restore, stop the container, then copy it back with `docker cp ./niisa-backup/. niisa:/data`, and start it again.
- **Stop or start:** `docker stop niisa`, `docker start niisa`. Open sandboxes do not survive a restart; committed work does.
- **Remove:** `docker rm -f niisa`, then `docker volume rm niisa-data` to delete the models as well (this cannot be undone).

## Running as a pod

The image runs anywhere a Linux container does (amd64 or arm64). In Kubernetes, give it a persistent volume at `/data` and a memory limit (niisa reads it and stays under it), and connect a client with `kubectl exec -i <pod> -- niisa connect /tmp/niisa.sock --wait 120` as the MCP command.

## What this preview does not do yet

- Niisa Explorer has no typing into cells: values change through an agent, or a CSV imported in the Explorer.
- No templates for time, versions or measures: dimensions are built element by element, or loaded from a file with `load_dimension`. Give months their dates as `date` attributes (`Start`, `End`).
- Memory is limited by the container: very large models need a matching Docker memory setting.
- Open sandboxes do not survive a restart of the container; committed work does.

## Reporting problems

Please send what you asked, what happened, the output of `docker logs niisa`, and if you can, the model's `niisa.log`.

## Licences and source

niisa is licensed under the GNU AGPL v3 only (`LICENSE`, with `NOTICE` and `THIRD-PARTY-NOTICES.txt`, in this bundle and in the image at `/usr/share/doc/niisa/`). It is a pre-release and comes without warranty: check its outputs before relying on them. `docker exec niisa niisa --version` prints the commit the image was built from and a link to that source.

The image is built on Debian 12 (`debian:bookworm-slim`), whose packages carry their own licences, some of them GPL or LGPL: each package's terms are in `/usr/share/doc/PACKAGE/copyright` inside the image, and Debian's sources are at https://sources.debian.org.
