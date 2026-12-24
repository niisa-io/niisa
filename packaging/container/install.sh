#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-only
# Install the niisa container on macOS or Linux: load the image for this machine, start the
# container (models kept in the Docker volume niisa-data), and print how to connect an MCP
# client. Run from the unpacked bundle: sh install.sh. Running it again updates the image and
# keeps the models.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)

if ! docker version >/dev/null 2>&1; then
  echo "Docker is not running (or not installed). Install Docker Desktop, OrbStack or Docker Engine, start it, and run this again." >&2
  exit 1
fi
ARCH=$(docker version --format '{{.Server.Arch}}')
IMAGE="$HERE/niisa-docker-$ARCH.tar.gz"
if [ ! -f "$IMAGE" ]; then
  echo "No image for $ARCH in this bundle (it has: $(ls "$HERE"/niisa-docker-*.tar.gz 2>/dev/null | xargs -n1 basename | tr '\n' ' '))." >&2
  exit 1
fi

docker load -i "$IMAGE"
if docker container inspect niisa >/dev/null 2>&1; then
  echo "Replacing the running niisa container (the models in volume niisa-data stay)."
  docker rm -f niisa >/dev/null
fi
docker run -d --init --name niisa --restart unless-stopped -p 127.0.0.1:8765:8765 -v niisa-data:/data niisa:latest >/dev/null

i=0
until docker exec niisa niisa connect /tmp/niisa.sock --probe 2>/dev/null; do
  i=$((i + 1))
  if [ $i -gt 60 ]; then
    echo "The server did not start. Its log:" >&2
    docker logs niisa >&2
    exit 1
  fi
  sleep 1
done

DOCKER=$(command -v docker)
cat <<EOF

niisa is running in the container 'niisa'. Connect an MCP client with this command:

  $DOCKER exec -i niisa niisa connect /tmp/niisa.sock --wait 120

  Claude Code:     claude mcp add niisa -- $DOCKER exec -i niisa niisa connect /tmp/niisa.sock --wait 120
  Claude Desktop:  in claude_desktop_config.json (Settings > Developer > Edit Config), then restart Desktop:
                   {"mcpServers": {"niisa": {"command": "$DOCKER",
                     "args": ["exec", "-i", "niisa", "niisa", "connect", "/tmp/niisa.sock", "--wait", "120"]}}}
  Gemini CLI:      the same "mcpServers" entry in ~/.gemini/settings.json

Then ask the agent to call describe_model. See INSTALL.md.

Niisa Explorer (in your browser): open the link this prints
  $DOCKER exec niisa cat /data/ui.url
EOF
