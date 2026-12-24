#!/bin/bash
# SPDX-License-Identifier: AGPL-3.0-only
# mem.sh BIN MODELS [ENV...]: start a server with the Explorer on 8799, wait until it serves, print the
# server memory summary and the sales model's, then stop it.
BIN=$1; M=$2; shift 2
cd ~/scale
( sleep 3600 | env "$@" NIISA_UI_TOKEN=scaletesttoken0001 $BIN serve $M --models --ui 8799 >/dev/null 2>mem.err ) &
for i in $(seq 1 600); do
  curl -s -m 5 -X POST -H "X-Niisa-Token: scaletesttoken0001" -d '{"tool":"memory_info","arguments":{}}' http://127.0.0.1:8799/call > memsrv.json 2>/dev/null && grep -q '"ok":true' memsrv.json && break
  sleep 2
done
curl -s -m 60 -X POST -H "X-Niisa-Token: scaletesttoken0001" -d '{"tool":"memory_info","arguments":{"model":"niisa-sales"}}' http://127.0.0.1:8799/call > memsales.json
python3 - <<'PY'
import json
s=json.load(open("memsrv.json"))["result"]; mb=lambda b: None if b is None else round(b/1e6)
print("process", mb(s["process_bytes"]), "accounted", mb(s["accounted_bytes"]), "unassigned", mb(s["unassigned_bytes"]), "heap (live allocations)", mb(s.get("heap_bytes")))
for m in s["models"]: print("  model", m.get("model") or m.get("name"), mb(m.get("total_bytes")))
PY
pkill -f "[u]i 8799"
