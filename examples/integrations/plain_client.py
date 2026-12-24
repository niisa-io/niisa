# SPDX-License-Identifier: Apache-2.0
"""niisa from plain Python: an MCP client in the standard library, with no agent and no API key.

    niisa init
    python3 plain_client.py                                  # the tools, one per line
    python3 plain_client.py describe_model '{"model": "Hockey Stick"}'

It runs the command `niisa mcp-config` writes, `niisa connect --start FOLDER`, and speaks MCP's
stdio transport to it: one JSON-RPC message per line, each way. NIISA (the niisa binary) and
NIISA_MODELS (the models folder) can be set. Any MCP client works the same way; this one shows
what goes over the wire, for scripts, tests and clients niisa has no recipe for."""
import json
import os
import subprocess
import sys
from pathlib import Path

NIISA = os.environ.get("NIISA", "niisa")
FOLDER = os.environ.get("NIISA_MODELS", str(Path.home() / ".local/niisa/models"))


def main():
    try:
        server = subprocess.Popen([NIISA, "connect", "--start", FOLDER], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
    except FileNotFoundError:
        sys.exit(f"error: the niisa program ({NIISA}) was not found: put it on PATH "
                 "(~/.cargo/bin after cargo install) or set NIISA to its full path")

    def send(message):
        server.stdin.write(json.dumps(message) + "\n")
        server.stdin.flush()

    def ask(id_, method, params):
        send({"jsonrpc": "2.0", "id": id_, "method": method, "params": params})
        for line in server.stdout:  # skip anything that is not this request's answer
            answer = json.loads(line)
            if answer.get("id") == id_:
                if "error" in answer:
                    sys.exit(f"error: {answer['error'].get('message')}")
                return answer["result"]
        sys.exit("error: the server closed the connection")

    ask(1, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                          "clientInfo": {"name": "plain_client", "version": "1"}})
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    if len(sys.argv) < 2:
        for tool in ask(2, "tools/list", {})["tools"]:
            print(tool["name"])
    else:
        arguments = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
        result = ask(2, "tools/call", {"name": sys.argv[1], "arguments": arguments})
        for part in result["content"]:  # a tool's answer is JSON text
            print(part.get("text", ""))
        if result.get("isError"):
            sys.exit(1)
    server.stdin.close()
    server.wait(timeout=30)


if __name__ == "__main__":
    main()
