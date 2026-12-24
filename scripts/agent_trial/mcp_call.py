# SPDX-License-Identifier: AGPL-3.0-only
"""Generic MCP stdio client (stands in for an MCP connection in your agent host).

Usage:
  python mcp_call.py --list -- <server command...>
  python mcp_call.py CALLS.jsonl -- <server command...>
  python mcp_call.py - -- <server command...>          (calls on stdin)

Each line of CALLS is {"tool": "<name>", "args": {...}}. All calls run in ONE
server session, in order, so a sandbox created by one call is visible to the
next. Each result is printed as JSON, followed by a separator line.
"""
import json
import subprocess
import sys


def main():
    argv = sys.argv[1:]
    if "--" not in argv:
        sys.exit(__doc__)
    sep = argv.index("--")
    opts, cmd = argv[:sep], argv[sep + 1:]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    next_id = [0]

    def rpc(method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            next_id[0] += 1
            msg["id"] = next_id[0]
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        if notify:
            return None
        while True:
            line = proc.stdout.readline()
            if not line:
                sys.exit("server closed the connection")
            resp = json.loads(line)
            if resp.get("id") == msg["id"]:
                return resp

    rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "mcp_call", "version": "1"}})
    rpc("notifications/initialized", notify=True)

    if opts == ["--list"]:
        print(json.dumps(rpc("tools/list"), indent=2))
    else:
        src = sys.stdin if opts == ["-"] else open(opts[0])
        for line in src:
            line = line.strip()
            if not line:
                continue
            call = json.loads(line)
            resp = rpc("tools/call", {"name": call["tool"], "arguments": call.get("args", {})})
            print(f"### {call['tool']}", flush=True)
            if "result" in resp:
                for part in resp["result"].get("content", []):
                    print(part.get("text", part))
                if resp["result"].get("isError"):
                    print("(isError: true)")
            else:
                print(json.dumps(resp, indent=2))
            print("-" * 60, flush=True)
    proc.stdin.close()
    proc.wait()


if __name__ == "__main__":
    main()
