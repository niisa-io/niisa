# SPDX-License-Identifier: AGPL-3.0-only
# Tiny stdio MCP client: python3 mcp.py ENGINE_DIR 'tool' '{"json":"args"}' ...  (pairs)
import json, subprocess, sys, time, resource
b = "/home/niisa/scale/src/engine/target/release/niisa"
p = subprocess.Popen([b, "serve", sys.argv[1]] + (["--memory-only"] if sys.argv[1].rstrip("/").endswith("engine") else ["--models"]), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
def call(i, tool, args):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n"); p.stdin.flush()
    r = json.loads(p.stdout.readline()); res = r.get("result", {})
    return "\n".join(c.get("text", "") for c in res.get("content", [])) or json.dumps(r)
def rss():
    return int(open(f"/proc/{p.pid}/status").read().split("VmRSS:")[1].split()[0]) // 1024
t = time.time(); call(0, "describe_model", {}); print(f"# load {time.time()-t:.1f}s rss {rss()} MB", file=sys.stderr)
a = sys.argv[2:]
for i in range(0, len(a), 2):
    t = time.time(); out = call(i + 1, a[i], json.loads(a[i + 1])); print(out); print(f"# {a[i]} {time.time()-t:.2f}s rss {rss()} MB", file=sys.stderr)
p.stdin.close(); p.wait()
