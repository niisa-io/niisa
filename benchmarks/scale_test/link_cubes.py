# SPDX-License-Identifier: AGPL-3.0-only
"""Every link cube's cells from a fresh server (each link filled in full at start), compared with
a file swarm.py --links-out wrote (the cells as a running server kept them up to date).

    NIISA_BIN=... python3 link_cubes.py RUN_DIR KEPT.json
"""
import json, signal, subprocess, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build import BIN  # noqa: E402
from swarm import Client, link_cubes  # noqa: E402

run, kept = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text())
sock = run / "links.sock"
sock.unlink(missing_ok=True)
server = subprocess.Popen([BIN, "serve", str(run / "models"), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=open(run / "server-links.err", "a"))
c = Client(sock)
fresh = link_cubes(c, run / "models")
c.close()
server.send_signal(signal.SIGTERM)
server.wait(600)
bad = 0
for k in sorted(set(kept) | set(fresh)):
    a, b = set(kept.get(k, [])), set(fresh.get(k, []))
    print(f"{k}: {len(b)} cells; {'same' if a == b else f'DIFFERENT: {len(a - b)} only kept, {len(b - a)} only fresh'}")
    for line in sorted(a ^ b)[:5]:
        print("   ", "kept " if line in a else "fresh", line)
    bad += a != b
print("link cubes:", len(fresh), "different:", bad)
sys.exit(1 if bad or not fresh else 0)
