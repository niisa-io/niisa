# SPDX-License-Identifier: AGPL-3.0-only
"""Power loss (Dec 20): what the disk may hold when the machine stops at any moment, and whether
niisa opens on it with every acknowledged change and no half of another.

A killed process loses nothing it has written; a machine that loses power also loses what was
written and not yet synced. So this records a server's system calls (strace, Linux) while it works,
replays them in a model of a disk, and after every one builds the states a power cut may leave:

  metadata  (names, renames, deletes) not yet synced: all lost, or all kept
  data      not yet synced: all kept, all lost (files empty), lost with the size kept (zeros),
            or the last write cut in half

Two disks: "journal" (ext4, xfs, APFS: a sync of any file also keeps every earlier name change) and
"strict" (POSIX: a name is kept only once its folder is synced). Each different state is opened with
a fresh server and compared with what the live server answered after the last acknowledged change,
or after the one under way (at the moment of a reply, only the first). Then it must take one more write.

    python3 benchmarks/power_loss.py OUT_DIR --binary PATH [--jobs 10] [--disk journal|strict]"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

CALLS = ("openat,open,creat,close,write,pwrite64,writev,pwritev,fsync,fdatasync,rename,renameat,renameat2,unlink,unlinkat,"
         "mkdir,mkdirat,rmdir,ftruncate,truncate,dup,dup2,dup3,fcntl,lseek,link,linkat,symlink,symlinkat,copy_file_range,"
         "sendfile,fallocate,msync,sync,syncfs,sync_file_range")
READ_ONLY = {"describe_model", "read_slice", "read_cells"}


class Server:
    def __init__(self, exe, folder, env=None, trace=None):
        cmd = [str(exe), "serve", str(folder), "--models"]
        if trace:
            cmd = ["strace", "-f", "-s", "100000000", "-xx", "-e", "trace=" + CALLS, "-o", str(trace)] + cmd
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, **(env or {})})
        self.n = 0

    def call(self, tool, args):
        self.n += 1
        self.p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": self.n, "method": "tools/call", "params": {"name": tool, "arguments": args}}) + "\n").encode())
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            raise RuntimeError("the server ended: " + self.p.stderr.read().decode(errors="replace")[-400:])
        r = json.loads(line)["result"]
        body = json.loads(r["content"][0]["text"])
        if r.get("isError"):
            raise RuntimeError(f"{tool}: {json.dumps(body)[:500]}")
        return body

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=60)
        self.p.stdout.close()
        self.p.stderr.close()


def snapshot(s, folder) -> dict:
    """Every model's version and every cell of its cubes; what the trash holds."""
    d = s.call("describe_model", {})
    names = [m["name"] for m in d["models"]] if "models" in d else [d.get("name") or d["model"]]
    out = {}
    for n in names:
        one = s.call("describe_model", {"model": n})
        cubes = {}
        for c in ("Sales", "Notes"):
            try:
                g = s.call("read_slice", {"model": n, "cube": c, "rows": {"dimension": "Item", "subset": "#_All"},
                                          "columns": {"dimension": "Month", "subset": "#_All"}, "include_empty": True, "limit": 200})
                cubes[c] = [g["columns"], [[r["row"], r["values"]] for r in g["rows"]]]
            except RuntimeError as e:
                cubes[c] = re.sub(r"sb\d+", "sb", str(e))[:160]
        out[n] = {"version": one["context"]["base_version"], "cubes": cubes}
    down = d.get("unavailable")
    if down:
        out["(unavailable)"] = down
    t = Path(folder) / ".trash"
    out["(trash)"] = sorted(x.name for x in t.iterdir()) if t.is_dir() else []
    return out


def work(exe, folder: Path, trace: Path):
    """The changes, one at a time; after each, what the server answers. Returns [(request id, name)], snapshots."""
    imp = folder / "Shop" / "import"
    env = {"NIISA_CHECKPOINT_BYTES": "2500"}
    s = Server(exe, folder, env, trace)
    steps, snaps = [], [snapshot(s, folder)]

    def do(tool, args, model="Shop"):
        if model:
            args = {"model": model, **args}
        b = s.call(tool, args)
        if tool not in ("create_sandbox", "export_model"):
            steps.append((s.n, tool))
            snaps.append(snapshot(s, folder))
        return b

    def sandbox(tool, args, model="Shop", **start):
        sid = s.call("create_sandbox", {"model": model, **start})["sandbox"]
        if tool:
            s.call(tool, {"model": model, "sandbox": sid, **args})
        do("commit_sandbox", {"sandbox": sid}, model)

    def cell(i, m, v, cube="Sales", model="Shop"):
        do("write_cells", {"cube": cube, "cells": [{"cell": {"Item": i, "Month": m}, "value": v}]}, model)

    for k in range(6):
        cell(f"I{k % 4}", f"M{k % 3 + 1}", str(10 + k))
    cell("I1", "M1", "a note of some length " * 6, "Notes")
    do("load_data", {"cube": "Sales", "file": "a.csv"})
    sandbox("add_elements", {"dimension": "Item", "under": "All", "elements": ["New"]})
    cell("New", "M2", "55")
    sandbox("rename", {"kind": "element", "dimension": "Item", "from": "I3", "to": "Third"})
    sandbox("save_rule", {"cube": "Sales", "rule": "rule last for leaves: [M4] = [M1] * 2"})
    sandbox("delete_element", {"dimension": "Item", "element": "I2"})
    v = snaps[-1]["Shop"]["version"]
    sandbox(None, {}, revert_version=v)
    do("load_dimension", {"dimension": "Item", "file": "items.csv"})
    do("load_data", {"cube": "Sales", "file": "a.csv", "mode": "add"})
    for k in range(8):
        cell("I0", "M2", str(100 + k))
        cell("I1", "M1", f"again {k} " * 12, "Notes")
    s.call("export_model", {"model": "Shop", "file": "shop.niisa.tar.gz"})
    do("import_model", {"file": "shop.niisa.tar.gz", "name": "Copy"}, None)
    cell("I0", "M1", "7", model="Copy")
    do("create_model", {"name": "Fresh"}, None)
    do("rename_model", {"model": "Copy", "name": "Second"}, None)
    cell("I0", "M1", "8", model="Second")
    do("delete_model", {"model": "Second"}, None)
    do("restore_model", {"model": "Second"}, None)
    cell("I0", "M1", "9", model="Second")
    s.close()
    return steps, snaps


LINE = re.compile(rb"^(\d+)\s+(.*)$")


def calls(trace: Path):
    """(name, arguments, result) of each finished call, in the order they finished."""
    waiting = {}
    with open(trace, "rb") as f:
        for raw in f:
            m = LINE.match(raw.rstrip(b"\n"))
            pid, text = m[1], m[2]
            if text.startswith((b"---", b"+++")):
                continue
            if text.endswith(b"<unfinished ...>"):
                waiting[pid] = text[:-len(b"<unfinished ...>")]
                continue
            if text.startswith(b"<..."):
                text = waiting.pop(pid) + text[text.index(b"resumed>") + 8:]
            at = text.rindex(b" = ")
            name, rest = text[:at].split(b"(", 1)
            result = text[at + 3:].split()[0]
            yield name.decode(), rest.rstrip().removesuffix(b")"), (int(result, 0) if re.fullmatch(rb"-?(0x)?[0-9a-f]+", result) else -1)


def strings(args: bytes):
    """The quoted strings of an argument list (strace -xx writes every byte as \\xNN)."""
    return [bytes.fromhex(x.replace(b"\\x", b"").decode()) for x in re.findall(rb'"((?:\\x[0-9a-f]{2})*)"', args)]


class Disk:
    """Files and folders as the process sees them, and which of its changes a sync has kept."""

    def __init__(self, root: Path):
        self.root, self.nodes, self.next = str(root), {}, 1
        self.base = self.take(root)
        self.ops = []  # ("data", node, offset, bytes) | ("size", node, n) | ("names", [(folder, name, node or None)])
        self.kept_data, self.kept_names = set(), {"journal": set(), "strict": set()}
        self.open_data, self.open_names = collections.defaultdict(list), []
        self.live = {n: (dict(v) if isinstance(v, dict) else bytearray(v)) for n, v in self.nodes.items()}

    def take(self, p: Path) -> int:
        n, self.next = self.next, self.next + 1
        self.nodes[n] = {x.name: self.take(x) for x in sorted(p.iterdir())} if p.is_dir() else p.read_bytes()
        return n

    def find(self, path: str):
        """(folder node, name, node or None); None for a path outside the folder."""
        path = os.path.normpath(path)
        if path == self.root:
            return 0, "", self.base
        if not path.startswith(self.root + "/"):
            return None
        at, parts = self.base, path[len(self.root) + 1:].split("/")
        for p in parts[:-1]:
            at = self.live[at][p]
        return at, parts[-1], self.live[at].get(parts[-1])

    def apply(self, state, op):
        if op[0] == "names":
            for folder, name, node in op[1]:
                if node is None:
                    state[folder].pop(name, None)
                else:
                    state[folder][name] = node
        elif op[0] == "data":
            b = state[op[1]]
            if len(b) < op[2]:
                b.extend(bytes(op[2] - len(b)))
            b[op[2]:op[2] + len(op[3])] = op[3]
        else:
            b = state[op[1]]
            del b[op[2]:]
            b.extend(bytes(op[2] - len(b)))

    def add(self, *op):
        i = len(self.ops)
        self.ops.append(op)
        self.apply(self.live, op)
        if op[0] == "names":
            self.open_names.append(i)
        else:
            self.open_data[op[1]].append(i)

    def new(self, folder: bool) -> int:
        n, self.next = self.next, self.next + 1
        self.nodes[n] = {} if folder else b""
        self.live[n] = {} if folder else bytearray()
        return n

    def sync(self, node: int):
        self.kept_data.update(self.open_data.pop(node, []))
        self.kept_names["journal"].update(self.open_names)  # one journal: every earlier name change
        if isinstance(self.live[node], dict):
            self.kept_names["strict"].update(i for i in self.open_names if any(f == node for f, _, _ in self.ops[i][1]))

    def states(self, disk: str):
        """The states a power cut now may leave: (what is lost, {path: bytes})."""
        names = [i for i, o in enumerate(self.ops) if o[0] == "names"]
        kept = self.kept_names[disk]
        loose = [i for v in self.open_data.values() for i in v if i not in self.kept_data]
        last = max(loose, default=None)
        for names_lost in ((False, True) if any(i not in kept for i in names) else (False,)):
            for data in (("kept", "lost", "zeros", "torn") if loose else ("kept",)):
                state = {n: (dict(v) if isinstance(v, dict) else bytearray(v)) for n, v in self.nodes.items()}
                for i, op in enumerate(self.ops):
                    if op[0] == "names":
                        if names_lost and i not in kept:
                            continue
                    elif i not in self.kept_data:
                        if data == "lost" or (data == "torn" and i != last and op[1] != self.ops[last][1]):
                            continue
                        if data == "zeros" and op[0] == "data":
                            op = ("data", op[1], op[2], bytes(len(op[3])))
                        if data == "torn" and i == last and op[0] == "data":
                            op = ("data", op[1], op[2], op[3][:len(op[3]) // 2])
                    self.apply(state, op)
                yield f"names {'lost' if names_lost else 'kept'}, data {data}", self.tree(state)

    def tree(self, state) -> dict:
        out = {}

        def walk(node, at):
            for name, n in state[node].items():
                p = at + name
                if isinstance(state[n], dict):
                    out[p + "/"] = b""
                    walk(n, p + "/")
                else:
                    out[p] = bytes(state[n])
        walk(self.base, "")
        return out


def replay(trace: Path, before: Path, real: Path, steps, disks):
    """Yield every different state: (disk, what is lost, after which call, steps acknowledged, files)."""
    d = Disk(before)
    d.root = str(real)
    fds, acked, replies, seen = {}, 0, b"", set()
    ids = [i for i, _ in steps]

    for number, (name, args, res) in enumerate(calls(trace)):
        if res < 0:
            continue
        first = args.split(b",", 1)[0].strip()
        changed, replied = True, False
        if name in ("openat", "open", "creat"):
            path = strings(args)[0].decode()
            at = d.find(path)
            if at is None:
                fds[res] = None
                continue
            folder, base, node = at
            changed = False
            if node is None:
                node = d.new(False)
                d.add("names", [(folder, base, node)])
                changed = True
            elif (b"O_TRUNC" in args or name == "creat") and len(d.live[node]):
                d.add("size", node, 0)
                changed = True
            fds[res] = [node, 0, b"O_APPEND" in args]
        elif name == "close":
            fds.pop(int(first), None)
            continue
        elif name in ("dup", "dup2", "dup3") or (name == "fcntl" and b"F_DUPFD" in args):
            fds[res] = fds.get(int(first))
            continue
        elif name == "lseek":
            if fds.get(int(first)):
                fds[int(first)][1] = res
            continue
        elif name in ("write", "writev", "pwrite64", "pwritev"):
            fd = int(first)
            data = b"".join(strings(args))[:res]
            if fd == 1:  # a reply: from here on the client knows
                replies += data
                while b"\n" in replies:
                    line, replies = replies.split(b"\n", 1)
                    got = json.loads(line).get("id")
                    if got in ids:
                        acked, replied = ids.index(got) + 1, True
                changed = True
            elif fds.get(fd):
                f = fds[fd]
                assert len(data) == res, (name, res, len(data))
                at = int(args.rsplit(b",", 1)[1]) if name.startswith("p") else (len(d.live[f[0]]) if f[2] else f[1])
                d.add("data", f[0], at, data)
                if not name.startswith("p"):
                    f[1] = at + res
            else:
                continue
        elif name == "ftruncate":
            f = fds.get(int(first))
            if not f:
                continue
            d.add("size", f[0], int(args.split(b",")[1]))
        elif name in ("fsync", "fdatasync"):
            f = fds.get(int(first))
            if not f:
                continue
            d.sync(f[0])
        elif name.startswith("rename"):
            a, b = (d.find(x.decode()) for x in strings(args)[:2])
            if a is None or b is None:
                raise RuntimeError(f"a rename across the folder's edge: {strings(args)}")
            d.add("names", [(a[0], a[1], None), (b[0], b[1], a[2])])
        elif name in ("unlink", "unlinkat", "rmdir", "mkdir", "mkdirat"):
            dirfd = first
            path = strings(args)[0].decode()
            if not path.startswith("/"):  # remove_dir_all works from folder descriptors
                if dirfd == b"AT_FDCWD" or not fds.get(int(dirfd)):
                    continue
                folder = fds[int(dirfd)][0]
                at = (folder, path, d.live[folder].get(path))
            else:
                at = d.find(path)
            if at is None:
                continue
            d.add("names", [(at[0], at[1], d.new(True) if name.startswith("mkdir") else None)])
        elif name == "fcntl":
            continue
        else:
            raise RuntimeError(f"a call this test does not know: {name}")
        if not changed:
            continue
        for disk in disks:
            for lost, tree in d.states(disk):
                h = hashlib.sha256()
                for p in sorted(tree):
                    if not p.endswith(".lock") and "/logs/" not in p and not p.startswith("logs/"):
                        h.update(p.encode() + b"\0" + hashlib.sha256(tree[p]).digest())
                key = (h.hexdigest(), acked, replied)
                if key not in seen:
                    seen.add(key)
                    yield {"disk": disk, "lost": lost, "call": number, "acked": acked, "replied": replied, "syscall": name}, tree
    touched = collections.Counter(re.sub(r"\d{3,}|[0-9a-f]{12,}", "N", p.split("/engine/")[-1]) for p in d.tree(d.live) if "/engine/" in p)
    print("files in the engine folders at the end:", dict(touched), flush=True)
    final = d.tree(d.live)
    now = {str(p.relative_to(real)) + ("/" if p.is_dir() else ""): (b"" if p.is_dir() else p.read_bytes()) for p in real.rglob("*") if p.is_dir() or p.is_file()}
    wrong = [p for p in set(final) | set(now) if final.get(p) != now.get(p)]
    if wrong:
        raise RuntimeError(f"the replay does not give the folder the server left: {sorted(wrong)[:8]}")


def verify(job):
    n, what, tree, want, names, exe, at, keep = job
    folder = Path(at) / f"s{n}"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    for p, data in tree.items():
        (folder / p).mkdir(parents=True, exist_ok=True) if p.endswith("/") else ((folder / p).parent.mkdir(parents=True, exist_ok=True), (folder / p).write_bytes(data))
    problem = None
    s = Server(exe, folder)
    try:
        got = snapshot(s, folder)
        if got not in want:
            problem = difference(got, want, names)
        else:
            s.call("write_cells", {"model": "Shop", "cube": "Sales", "cells": [{"cell": {"Item": "I0", "Month": "M3"}, "value": "4321"}]})
            s.close()
            s = Server(exe, folder)
            again = snapshot(s, folder)
            if again["Shop"]["version"] != got["Shop"]["version"] + 1 or "4321" not in json.dumps(again["Shop"]):
                problem = "the next write did not stay"
    except Exception as e:  # noqa: BLE001
        problem = "does not open or answer: " + str(e)[-300:]
    finally:
        s.p.kill()
        s.p.wait()
    if problem:
        shutil.rmtree(Path(keep) / f"s{n}", ignore_errors=True)
        shutil.copytree(folder, Path(keep) / f"s{n}")
    shutil.rmtree(folder, ignore_errors=True)
    return n, what, problem


def difference(got, want, names) -> str:
    out = []
    for k in sorted(set(got) | set(want[0])):
        if got.get(k) != want[0].get(k):
            a, b = got.get(k), want[0].get(k)
            if isinstance(a, dict) and isinstance(b, dict):
                out.append(f"{k}: version {a['version']}, acknowledged {b['version']}" + ("" if a["version"] != b["version"] else ", cells differ"))
            else:
                out.append(f"{k}: " + ("missing" if a is None else json.dumps(a)[:260] if not isinstance(a, dict) else "there, and should not be"))
    return f"after {names}: " + "; ".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--binary", type=Path, required=True)
    ap.add_argument("--jobs", type=int, default=10)
    ap.add_argument("--disk", default="journal,strict")
    ap.add_argument("--scratch", default="/dev/shm")
    a = ap.parse_args()
    out = a.out.resolve()
    shutil.rmtree(out, ignore_errors=True)
    folder = out / "models"
    shop = folder / "Shop"
    (shop / "import").mkdir(parents=True)
    (shop / "data").mkdir()
    grid = ["All"] + [f"  I{i}" for i in range(4)]
    doc = {"format": 1, "name": "Shop", "dimensions": [{"name": "Item", "hierarchies": {"Main": grid}},
                                                     {"name": "Month", "hierarchies": {"Year": ["Year"] + [f"  M{m}" for m in range(1, 5)]}},
                                                     {"name": "Word", "hierarchies": {"Word": ["Word"]}, "elements": {"Word": {"type": "text"}}}],
           "cubes": [{"name": "Sales", "dimensions": ["Item", "Month"]},
                     {"name": "Notes", "dimensions": ["Item", "Month", "Word"], "type_dimensions": ["Word"]}]}
    (shop / "model.json").write_text(json.dumps(doc))
    (shop / "import" / "a.csv").write_text("Item,Month,value\n" + "".join(f"I{i},M{m},{i * 10 + m}\n" for i in range(3) for m in range(1, 4)))
    (shop / "import" / "items.csv").write_text("element,parent,Colour\nX1,All,Red\nX2,All,Blue\n")
    subprocess.run([a.binary, "compile", shop, "--out", shop / "engine"], check=True, capture_output=True)
    before = out / "before"
    shutil.copytree(folder, before)
    trace = out / "trace"
    steps, snaps = work(a.binary, folder, trace)
    print(f"{len(steps)} changes, {trace.stat().st_size / 1e6:.1f} MB of calls", flush=True)
    scratch = Path(a.scratch) / f"power-{os.getpid()}"
    bad, counts = [], collections.Counter()
    (out / "failed").mkdir()

    def jobs():
        for n, (what, tree) in enumerate(replay(trace, before, folder, steps, a.disk.split(","))):
            k = what["acked"]
            name = f"{k} ({steps[k - 1][1] if k else 'start'}), next {steps[k][1] if k < len(steps) else 'end'}"
            yield n, what, tree, snaps[k:k + (1 if what["replied"] else 2)], name, a.binary, scratch, out / "failed"

    with concurrent.futures.ThreadPoolExecutor(a.jobs) as pool:
        waiting = set()
        for job in jobs():
            waiting.add(pool.submit(verify, job))
            if len(waiting) >= 4 * a.jobs:
                done, waiting = concurrent.futures.wait(waiting, return_when=concurrent.futures.FIRST_COMPLETED)
                for f in done:
                    tell(f.result(), counts, bad, out)
        for f in concurrent.futures.as_completed(waiting):
            tell(f.result(), counts, bad, out)
    shutil.rmtree(scratch, ignore_errors=True)
    print(f"\n{sum(counts.values())} states opened: {dict(counts)}")
    kinds = collections.Counter((w["disk"], p[:150]) for _, w, p in sorted(bad, key=lambda b: b[0]))
    for (disk, p), c in kinds.most_common(40):
        print(f"  {c:5} {disk}: {p}")
    return 1 if bad else 0


def tell(result, counts, bad, out):
    n, what, problem = result
    counts[f"{what['disk']} {'BAD' if problem else 'ok'}"] += 1
    if problem:
        bad.append(result)
        with open(out / "bad.jsonl", "a") as f:
            f.write(json.dumps({"n": n, **what, "problem": problem}) + "\n")


if __name__ == "__main__":
    sys.exit(main())
