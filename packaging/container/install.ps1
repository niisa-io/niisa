# SPDX-License-Identifier: AGPL-3.0-only
# Install the niisa container on Windows (Docker Desktop): load the image for this machine, start
# the container (models kept in the Docker volume niisa-data), and print how to connect an MCP
# client. Run from the unpacked bundle: powershell -ExecutionPolicy Bypass -File install.ps1
# Running it again updates the image and keeps the models.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

docker version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Error "Docker is not running (or not installed). Install Docker Desktop, start it, and run this again."
}
$arch = (docker version --format '{{.Server.Arch}}').Trim()
$image = Join-Path $here "niisa-docker-$arch.tar.gz"
if (-not (Test-Path $image)) { Write-Error "No image for $arch in this bundle." }

docker load -i $image
docker container inspect niisa *> $null
if ($LASTEXITCODE -eq 0) {
    Write-Host "Replacing the running niisa container (the models in volume niisa-data stay)."
    docker rm -f niisa | Out-Null
}
docker run -d --init --name niisa --restart unless-stopped -p 127.0.0.1:8765:8765 -v niisa-data:/data niisa:latest | Out-Null

$ready = $false
for ($i = 0; $i -lt 60; $i++) {
    docker exec niisa niisa connect /tmp/niisa.sock --probe *> $null
    if ($LASTEXITCODE -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 1
}
if (-not $ready) { docker logs niisa; Write-Error "The server did not start (its log is above)." }

Write-Host @"

niisa is running in the container 'niisa'. Connect an MCP client with this command:

  docker exec -i niisa niisa connect /tmp/niisa.sock --wait 120

  Claude Code:     claude mcp add niisa -- docker exec -i niisa niisa connect /tmp/niisa.sock --wait 120
  Claude Desktop:  in claude_desktop_config.json (Settings > Developer > Edit Config), then restart Desktop:
                   {"mcpServers": {"niisa": {"command": "docker",
                     "args": ["exec", "-i", "niisa", "niisa", "connect", "/tmp/niisa.sock", "--wait", "120"]}}}
  Gemini CLI:      the same "mcpServers" entry in %USERPROFILE%\.gemini\settings.json

Then ask the agent to call describe_model. See INSTALL.md.

Niisa Explorer (in your browser): open the link this prints
  docker exec niisa cat /data/ui.url
"@
