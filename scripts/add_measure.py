# SPDX-License-Identifier: AGPL-3.0-only
# restructure_cube add at full size (docs/cube-restructure.md, Order of work step 4), agent tools only.
# A cube gains one more dimension, made with add:
#   1. export the cube's input cells (the checksum to compare with);
#   2. add a one-element dimension, commit;
#   3. restructure_cube add it to the cube in a sandbox (the engine copies the cells), read there;
#   4. commit; read in the base;
#   5. export the cube and check it holds exactly the cells it held (order-free checksum, the new
#      column left out, every row on the new element);
#   6. restart (the cube's files were written before the add: read through it) and check again;
#   7. restore_version to before step 2, commit, check, restart, check.
# Each step records seconds and the server's peak RSS (sampled every 0.25 s).
# usage: python3 add_measure.py BIN MODELS OUT.json [MODEL] [CUBE]
import csv, hashlib, json, os, subprocess, sys, threading, time

BIN, MODELS, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
M = sys.argv[4] if len(sys.argv) > 4 else "niisa-sales"
CUBE = sys.argv[5] if len(sys.argv) > 5 else "Monthly Sales"
NEWDIM, AT = "Remodel Scenario", "Base"
IMPORT = os.path.join(MODELS, M, "import")
EXP, EXP2 = "add_measure_before.csv", "add_measure_after.csv"
out = {"bin": BIN, "model": M, "cube": CUBE, "steps": []}
p = None
n = 0


def save():
    json.dump(out, open(OUT, "w"), indent=1)


def start():
    global p
    p = subprocess.Popen([BIN, "serve", MODELS, "--models"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=open(OUT + ".err", "a"), text=True)


def stop():
    p.stdin.close()
    p.wait(timeout=1800)


def call(tool, args):
    global n
    n += 1
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call",
                              "params": {"name": tool, "arguments": dict(args, model=M)}}) + "\n")
    p.stdin.flush()
    line = p.stdout.readline()
    if not line:
        raise RuntimeError(f"server exited during {tool}")
    r = json.loads(line)
    res = r.get("result", {})
    text = "\n".join(c.get("text", "") for c in res.get("content", []))
    err = bool("error" in r or res.get("isError"))
    try:
        return json.loads(text), err
    except Exception:
        return {"text": text[:3000]}, err


def rss():
    try:
        return int(open(f"/proc/{p.pid}/status").read().split("VmRSS:")[1].split()[0]) // 1024
    except FileNotFoundError:  # macOS, for a local trial
        o = subprocess.run(["ps", "-o", "rss=", "-p", str(p.pid)], capture_output=True, text=True).stdout.strip()
        return int(o or 0) // 1024


peak = [0]


def sampler():
    while True:
        try:
            if p and p.poll() is None:
                peak[0] = max(peak[0], rss())
        except Exception:
            pass
        time.sleep(0.25)


threading.Thread(target=sampler, daemon=True).start()


def step(name, fn):
    before = rss() if p.poll() is None else 0
    peak[0] = before
    t = time.time()
    try:
        res, err = fn()
    except Exception as e:  # a crash is a result too
        res, err = {"exception": repr(e)}, True
    rec = {"step": name, "s": round(time.time() - t, 1), "error": err, "rss_before_mb": before,
           "rss_peak_mb": peak[0], "rss_after_mb": rss() if p.poll() is None else None,
           "result": json.dumps(res)[:2000]}
    out["steps"].append(rec)
    save()
    print(name, rec["s"], "s err", err, "rss", before, "->", rec["rss_peak_mb"], "peak ->", rec["rss_after_mb"],
          rec["result"][:300], flush=True)
    if err:
        out["stopped_at"] = name
        save()
        raise SystemExit(f"stopped at {name}")
    return res


def digest(path, drop=None, on=None):
    """Rows and an order-free checksum of a cube export; drop names a column to leave out, and
    every row must hold `on` in it (else counted in off)."""
    rows, total, off = 0, 0, 0
    with open(path, newline="") as f:
        r = csv.reader(f)
        head = next(r)
        keep = [i for i, h in enumerate(head) if h != drop]
        at = head.index(drop) if drop in head else None
        for row in r:
            if at is not None and row[at] != on:
                off += 1
            key = "\x1f".join(row[i] for i in keep).encode()
            total = (total + int.from_bytes(hashlib.blake2b(key, digest_size=8).digest(), "big")) % (1 << 64)
            rows += 1
    return {"rows": rows, "sum": total, "header": [head[i] for i in keep], "off": off, "has_dim": at is not None}


def check(label, with_dim):
    def run():
        r, err = call("export", {"what": "cube", "name": CUBE, "file": EXP2})
        if err:
            return r, err
        got = digest(os.path.join(IMPORT, EXP2), drop=NEWDIM if with_dim else None, on=AT)
        os.remove(os.path.join(IMPORT, EXP2))
        want = out["original"]
        same = got["rows"] == want["rows"] and got["sum"] == want["sum"] and got["header"] == want["header"] and not got["off"] \
            and got["has_dim"] == with_dim
        out.setdefault("checks", {})[label] = same
        return {"same": same, "got": got, "want": want}, not same
    return run


def sample_reads(sandbox=None, with_dim=False):
    """A few cells read (the first rows of the export), to time reads and see values."""
    cells = [dict(c, **({NEWDIM: AT} if with_dim else {})) for c in out["sample"]]
    args = {"cube": CUBE, "cells": cells, **({"sandbox": sandbox} if sandbox else {})}
    r, err = call("read_cells", args)
    if not err:
        got = [c.get("value") for c in r.get("cells", [])]
        bad = [i for i, (g, w) in enumerate(zip(got, out["sample_values"])) if g != w]
        return {"values": got[:5], "differ": bad}, bool(bad)
    return r, err


start()
d = step("load", lambda: call("describe_model", {}))
cube = next(c for c in d["cubes"] if c["name"] == CUBE)
dims = cube["dimensions"]
out["dims"] = dims
out["v_before"] = d["context"]["base_version"]
step("export cube", lambda: call("export", {"what": "cube", "name": CUBE, "file": EXP}))


def original():
    path = os.path.join(IMPORT, EXP)
    out["original"] = digest(path)
    sample = []
    with open(path, newline="") as f:
        r = csv.reader(f)
        head = next(r)
        for row in r:
            sample.append(row)
            if len(sample) == 20:
                break
    os.remove(path)
    out["sample"] = [dict(zip(head[:-1], row[:-1])) for row in sample]
    return {"rows": out["original"]["rows"], "header": head}, False


step("checksum (script)", original)
vals, err = call("read_cells", {"cube": CUBE, "cells": out["sample"]})
out["sample_values"] = [c.get("value") for c in vals.get("cells", [])]


def new_dim():
    sb, err = call("create_sandbox", {"name": "dim"})
    if err:
        return sb, err
    r, err = call("add_dimension", {"sandbox": sb["sandbox"], "dimension": {
        "name": NEWDIM, "description": "Measurement: one element", "hierarchies": {"Scenarios": [AT]}}})
    if err:
        return r, err
    return call("commit_sandbox", {"sandbox": sb["sandbox"]})


step("add_dimension, commit", new_dim)
sb = step("create_sandbox", lambda: call("create_sandbox", {"name": "add"}))["sandbox"]
step("restructure_cube add", lambda: call("restructure_cube", {"sandbox": sb, "cube": CUBE, "steps": [{"add": NEWDIM}]}))
step("read in sandbox (20 cells)", lambda: sample_reads(sb, True))
step("diff_sandbox", lambda: call("diff_sandbox", {"sandbox": sb}))
step("commit_sandbox", lambda: call("commit_sandbox", {"sandbox": sb}))
step("read in base (20 cells)", lambda: sample_reads(None, True))
step("export + check", check("after add", True))
stop()
start()
step("load after restart", lambda: call("describe_model", {}))
step("read after restart (20 cells)", lambda: sample_reads(None, True))
step("export + check after restart", check("after restart", True))


def restore():
    r, err = call("create_sandbox", {"name": "back", "restore_version": out["v_before"]})
    if err:
        return r, err
    out["restore_answer"] = json.dumps(r)[:3000]
    return call("commit_sandbox", {"sandbox": r["sandbox"]})


step(f"restore_version {out['v_before']}, commit", restore)
step("read after restore (20 cells)", lambda: sample_reads())
step("export + check after restore", check("after restore", False))
stop()
start()
step("load after restore + restart", lambda: call("describe_model", {}))
step("export + check after restore + restart", check("after restore + restart", False))
stop()
out["done"] = True
save()
print("done", flush=True)
