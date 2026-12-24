# SPDX-License-Identifier: AGPL-3.0-only
"""Prototype of swarm rounds (docs/swarm-design.md): tasks, claims, proposals, merges, approval.

It wraps an `Api` and settles behaviour on small models; it is not part of the MCP server. Every
call goes through `call(principal, op, now, **args)`, which is the only door: what a principal may do
follows from its role and its lease, never from what it says. Calls that succeed are kept in `log`;
`Swarm.replay` runs a log over a fresh Api and reaches the same state, which is how a restart is
tested. Time is passed in, so a run repeats.

A worker reads the base as it was at its task's version. A proposal is stale when a call it made
under the lease would answer differently now, leaving out what merges of its own wave changed:
tasks of one wave are planned apart on purpose, and their scopes cannot overlap."""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .api import Api, ApiError, _Sandbox
from .errors import NiisaError

ROLES = ["human", "controller", "manager", "worker"]
READS = ["read_slice", "read_cells", "explain_cell", "drill_through", "describe_model", "search_elements"]
MAY = {
    "human": READS + ["open_round", "freeze", "thaw", "approve", "return_round", "reopen_task", "status"],
    "controller": READS + ["open_round", "freeze", "approve_merge", "recommend", "reopen_task", "return_proposal", "status"],
    "manager": READS + ["merge", "return_proposal", "status"],
    "worker": READS + ["claim", "submit", "release"],
}
CHANGES = ["open_round", "claim", "submit", "release", "merge", "approve_merge", "recommend", "approve", "return_round", "return_proposal", "reopen_task"]


class SwarmError(ApiError):
    """A swarm call refused: nothing changed."""


@dataclass
class Task:
    id: str
    wave: int
    manager: str
    cube: str
    where: Dict[str, str]
    state: str = "waiting"  # waiting, ready, claimed, submitted, accepted, failed
    version: Optional[int] = None  # what its worker reads
    worker: Optional[str] = None
    lease_end: float = 0
    tries: int = 0
    reads: List[Tuple[str, dict, str]] = field(default_factory=list)  # (tool, args, digest of the answer)
    proposal: Optional[str] = None
    notes: List[str] = field(default_factory=list)  # why earlier tries came back


@dataclass
class Proposal:
    id: str
    task: str
    author: str
    version: int
    cells: Dict[Tuple[str, tuple], object]
    reads: List[Tuple[str, dict, str]]
    reason: str
    flags: List[str]
    state: str = "submitted"  # submitted, accepted, returned, stale
    merged: Optional[int] = None


@dataclass
class Merge:
    id: str
    manager: str
    proposals: List[str]
    adjust: Dict[Tuple[str, tuple], object]
    reason: str
    state: str = "pending"  # pending (waits for a second approver), committed, dropped
    version: Optional[int] = None


def _clean(result):
    """An answer without what changes although no number did."""
    if isinstance(result, dict):
        return {k: _clean(v) for k, v in result.items() if k not in ("context", "history", "note")}
    return [_clean(v) for v in result] if isinstance(result, list) else result


def _digest(result) -> str:
    return hashlib.sha256(json.dumps(_clean(result), sort_keys=True, default=str).encode()).hexdigest()


class Swarm:
    def __init__(self, api: Api, principals: Dict[str, str], lease: float = 600, tries: int = 3) -> None:
        bad = {r for r in principals.values()} - set(ROLES)
        if bad:
            raise SwarmError(f"Unknown role {sorted(bad)[0]!r}.", ROLES, "Give each principal one of these roles.")
        self.api, self.principals, self.lease, self.tries = api, dict(principals), lease, tries
        self.state = "none"  # none, open, recommended, approved
        self.frozen = False
        self.wave = 0
        self.slices: List[dict] = []  # frozen during the round
        self.limit: Optional[float] = None
        self.tasks: Dict[str, Task] = {}
        self.proposals: Dict[str, Proposal] = {}
        self.merges: Dict[str, Merge] = {}
        self.recommended: Optional[dict] = None
        self.approved: Optional[dict] = None
        self.done: Dict[Tuple[str, str], Tuple[str, dict]] = {}  # (principal, op_id) -> (arguments, answer)
        self.log: List[tuple] = []
        self._engines: Dict[tuple, object] = {}

    # ----- the only door ------------------------------------------------------------------------
    def call(self, principal: str, op: str, now: float, **args):
        role = self.principals.get(principal)
        if role is None:
            raise SwarmError(f"Unknown principal {principal!r}.", sorted(self.principals), "Use a known principal.")
        if op not in MAY[role]:
            raise SwarmError(f"A {role} may not {op}.", MAY[role], "Use one of the calls open to this role.")
        if self.frozen and op in CHANGES:
            raise SwarmError("The round is frozen: nothing changes until a human thaws it.", ["status"], "Wait, or ask a human.")
        self._expire(now)
        args = copy.deepcopy(args)
        op_id = args.pop("op_id", None)
        said = json.dumps([op, args], sort_keys=True, default=str)
        if op_id is not None and (principal, op_id) in self.done:
            before, answer = self.done[principal, op_id]
            if before != said:
                raise SwarmError(f"op_id {op_id!r} was used for a different call.", None, "Use a new op_id for a new call.")
            return copy.deepcopy(answer)
        answer = self._read(principal, op, now, args) if op in READS else getattr(self, "_" + op)(principal, now, **args)
        if op_id is not None:
            self.done[principal, op_id] = (said, copy.deepcopy(answer))
        self.log.append((principal, op, now, args, op_id))
        return answer

    @classmethod
    def replay(cls, api: Api, principals: Dict[str, str], log: List[tuple], **settings) -> "Swarm":
        s = cls(api, principals, **settings)
        for principal, op, now, args, op_id in log:
            s.call(principal, op, now, **args, **({"op_id": op_id} if op_id is not None else {}))
        return s

    # ----- slices -------------------------------------------------------------------------------
    def _under(self, cube: str, where: Dict[str, str]) -> Dict[int, Set[int]]:
        """Per position of the cube a slice limits: the leaves under its element (the element itself
        for a leaf, or for a total written nowhere but as a cell of its own)."""
        c = self.api._cube(cube)
        out = {}
        for d, name in where.items():
            pos = c.dim_index(d)
            e = c.dims[pos].resolve(name)
            out[pos] = {i for i in self._below(c.dims[pos], e.id)}
        return out

    @staticmethod
    def _below(dim, root: int) -> Set[int]:
        out, todo = set(), [root]
        while todo:
            e = todo.pop()
            if e not in out:
                out.add(e)
                todo += [child for child, _ in dim.elements[e].children]
        return out

    def _inside(self, key: Tuple[str, tuple], cube: str, where: Dict[str, str]) -> bool:
        return key[0] == self.api._cube(cube).name and all(key[1][p] in ids for p, ids in self._under(cube, where).items())

    def _overlap(self, a: Task, b: Task) -> bool:
        if self.api._cube(a.cube).name != self.api._cube(b.cube).name:
            return False
        x, y = self._under(a.cube, a.where), self._under(b.cube, b.where)
        return all(x[p] & y[p] for p in x.keys() & y.keys())

    def _label(self, key: Tuple[str, tuple]) -> str:
        c = self.api._cube(key[0])
        return f"{key[0]} " + ", ".join(f"{d}={e}" for d, e in c.names(key[1]).items())

    # ----- reading at a version -----------------------------------------------------------------
    def _engine_at(self, version: int, without: frozenset = frozenset()):
        """The base as it was after `version`, plus later commits not in `without` (None in without:
        no later commit at all)."""
        key = (version, without, self.api.version if None not in without else None)
        if key not in self._engines:
            if any(h["version"] > version for h in self.api.structure_history):
                raise SwarmError("The model's structure changed since this version.", None, "Structure is frozen during a round.")
            engine = self.api._build({})
            for (cube, coord), entries in self.api.history.items():
                later = [e for e in entries if e["version"] > version]
                if later:
                    kept = [] if None in without else [e for e in later if e["version"] not in without]
                    engine.write(cube, coord, kept[-1]["new"] if kept else later[0]["old"])
            self._engines[key] = engine
        return self._engines[key]

    def _at(self, engine, version: int, run):
        """Run an Api call against an engine, as a sandbox nobody else can see or name."""
        sb = _Sandbox("#swarm", "#swarm", "base", version, engine, patterns=dict(self.api.patterns), subsets=self.api._copy_subsets())
        self.api.sandboxes["#swarm"] = sb
        try:
            return run(sb)
        finally:
            del self.api.sandboxes["#swarm"]

    def _run_read(self, op: str, args: dict, engine, version: int):
        return self._at(engine, version, lambda sb: getattr(self.api, op)(**args, sandbox="#swarm"))

    def _read(self, principal: str, op: str, now: float, args: dict):
        if "sandbox" in args:
            raise SwarmError("Reads in a round are of a version, not of a sandbox.", None, "Leave sandbox out.")
        task = self._held(principal, now)
        if self.principals[principal] == "worker" and task is None:
            raise SwarmError("A worker reads under a task's lease.", ["claim"], "Claim a task first.")
        version = task.version if task else self.api.version
        answer = self._run_read(op, args, self._engine_at(version, frozenset([None])), version)
        answer["context"] = {"state": f"version {version}"}
        if isinstance(answer.get("history"), list):  # what was committed later is not part of this version
            answer["history"] = [h for h in answer["history"] if h.get("version", 0) <= version]
        if task:
            task.lease_end = now + self.lease
            if op in ("explain_cell",):  # what it was told is the cell's value
                cells = {"cube": args["cube"], "cells": [args["cell"]]}
                task.reads.append(("read_cells", cells, _digest(self._run_read("read_cells", cells, self._engine_at(version, frozenset([None])), version))))
            elif op in ("read_slice", "read_cells", "drill_through"):
                task.reads.append((op, args, _digest(answer)))
        return answer

    def _stale(self, p: Proposal) -> Optional[str]:
        """The first call the proposal rests on that would answer differently now."""
        wave = self.tasks[p.task].wave
        own = frozenset(m.version for m in self.merges.values() if m.version and any(self.tasks[self.proposals[x].task].wave == wave for x in m.proposals))
        engine = self._engine_at(p.version, own)
        for op, args, digest in p.reads:
            if _digest(self._run_read(op, args, engine, p.version)) != digest:
                return f"{op} {json.dumps(args, sort_keys=True)}"
        return None

    # ----- rounds -------------------------------------------------------------------------------
    def _open_round(self, principal: str, now: float, tasks: List[dict], frozen: List[dict] = (), limit: Optional[float] = None):
        if self.state != "none":
            raise SwarmError(f"The round is {self.state}.", None, "One round at a time.")
        if not tasks:
            raise SwarmError("A round needs tasks.", None, "Give at least one task.")
        made: Dict[str, Task] = {}
        for t in tasks:
            x = Task(t["id"], t.get("wave", 1), t["manager"], t["cube"], dict(t["where"]))
            if x.id in made:
                raise SwarmError(f"Two tasks are called {x.id!r}.", None, "Give each task its own id.")
            if self.principals.get(x.manager) != "manager":
                raise SwarmError(f"{x.manager!r} is not a manager.", [p for p, r in self.principals.items() if r == "manager"], "Give each task a manager.")
            self._under(x.cube, x.where)
            for y in made.values():
                if x.wave == y.wave and self._overlap(x, y):
                    raise SwarmError(f"Tasks {y.id!r} and {x.id!r} of wave {x.wave} cover some of the same cells.", None, "Make their scopes apart, or put them in different waves.")
            made[x.id] = x
        for s in frozen:
            self._under(s["cube"], s["where"])
        self.tasks, self.slices, self.limit, self.state = made, [dict(s) for s in frozen], limit, "open"
        self._next_wave()
        return {"tasks": len(made), "wave": self.wave, "version": self.api.version}

    def _next_wave(self) -> None:
        """Open the first wave with work left: its tasks read the base as it is now."""
        left = [t.wave for t in self.tasks.values() if t.state not in ("accepted",)]
        self.wave = min(left) if left else 0
        for t in self.tasks.values():
            if t.wave == self.wave and t.state in ("waiting", "ready"):
                t.state, t.version = "ready", self.api.version

    def _expire(self, now: float) -> None:
        if self.frozen:
            return  # nobody can renew or submit
        for t in self.tasks.values():
            if t.state == "claimed" and now >= t.lease_end:
                self._back(t, "the lease ended")

    def _back(self, t: Task, why: str) -> None:
        t.notes.append(why)
        t.worker, t.proposal, t.reads = None, None, []
        t.version = self.api.version
        t.state = "failed" if t.tries >= self.tries else "ready"
        if t.wave != self.wave and t.state == "ready":
            t.state = "waiting" if t.wave > self.wave else "ready"

    def _held(self, principal: str, now: float) -> Optional[Task]:
        return next((t for t in self.tasks.values() if t.state == "claimed" and t.worker == principal and now < t.lease_end), None)

    def _claim(self, principal: str, now: float):
        if self.state != "open":
            raise SwarmError("No round is open.", None, "Wait for one.")
        if self._held(principal, now):
            raise SwarmError("This worker holds a task already.", ["submit", "release"], "Finish it first.")
        t = next((t for t in self.tasks.values() if t.state == "ready" and t.wave == self.wave), None)
        if t is None:
            return {"task": None}
        t.state, t.worker, t.lease_end, t.reads = "claimed", principal, now + self.lease, []
        t.tries += 1
        return {"task": t.id, "cube": t.cube, "where": dict(t.where), "version": t.version, "lease_end": t.lease_end, "earlier": list(t.notes)}

    def _release(self, principal: str, now: float):
        t = self._held(principal, now)
        if t is None:
            raise SwarmError("This worker holds no task.", ["claim"], "Claim one first.")
        self._back(t, "released")
        return {"task": t.id, "state": t.state}

    def _submit(self, principal: str, now: float, cells: List[dict], reason: str, spread: Optional[str] = None, mode: str = "set"):
        t = self._held(principal, now)
        if t is None:
            raise SwarmError("This worker holds no task: its lease may have ended.", ["claim"], "Claim a task first.")
        if not reason or not reason.strip():
            raise SwarmError("A proposal needs a reason.", None, "Say why in a sentence.")
        engine = copy.deepcopy(self._engine_at(t.version, frozenset([None])), dict(self.api._shared or {}))

        def write(sb):
            self.api.write_cells(sandbox="#swarm", cube=t.cube, cells=cells, spread=spread, mode=mode)
            return {k: w.value for k, w in sb.writes.items()}
        writes = self._at(engine, t.version, write)
        self._allowed(writes, [t])
        base = self._engine_at(t.version, frozenset([None]))
        flags = []
        for k, v in writes.items():
            old = base.value(*k)
            if self.limit is not None:
                try:
                    a, b = float(old or 0), float(v or 0)
                except ValueError:
                    continue  # text
                if abs(b - a) > self.limit * abs(a):
                    flags.append(f"{self._label(k)}: {old} to {v}")
        p = Proposal(f"p{len(self.proposals) + 1}", t.id, principal, t.version, writes, list(t.reads), reason, flags)
        self.proposals[p.id] = p
        t.state, t.proposal = "submitted", p.id
        return {"proposal": p.id, "cells": len(writes), "flags": flags}

    def _allowed(self, writes, tasks: List[Task]) -> None:
        for k in writes:
            if not any(self._inside(k, t.cube, t.where) for t in tasks):
                raise SwarmError(f"{self._label(k)} is outside the claimed scope.", [json.dumps({"cube": t.cube, "where": t.where}) for t in tasks], "Write only inside the task's scope.")
            for s in self.slices:
                if self._inside(k, s["cube"], s["where"]):
                    raise SwarmError(f"{self._label(k)} is frozen during the round.", [json.dumps(s)], "Leave a note for the controller instead.")

    # ----- managers -----------------------------------------------------------------------------
    def _mine(self, principal: str, ids: List[str]) -> List[Proposal]:
        out = []
        if not ids or len(set(ids)) != len(ids):
            raise SwarmError("Name each proposal once.", None, "Give at least one proposal.")
        for i in ids:
            p = self.proposals.get(i)
            if p is None or p.state != "submitted":
                raise SwarmError(f"{i!r} is not a proposal waiting for review.", [x.id for x in self.proposals.values() if x.state == "submitted"], "Pick one that is waiting.")
            if self.principals[principal] == "manager" and self.tasks[p.task].manager != principal:
                raise SwarmError(f"{i!r} belongs to another manager.", None, "Review your own area's proposals.")
            if p.author == principal:
                raise SwarmError("Nobody reviews their own proposal.", None, "Another principal must.")
            out.append(p)
        return out

    def _return_proposal(self, principal: str, now: float, proposal: str, reason: str):
        p = self._mine(principal, [proposal])[0]
        if any(m.state == "pending" and proposal in m.proposals for m in self.merges.values()):
            raise SwarmError("The proposal is in a merge waiting for approval.", None, "Let that be decided first.")
        p.state = "returned"
        t = self.tasks[p.task]
        self._back(t, reason)
        return {"task": t.id, "state": t.state}

    def _merge(self, principal: str, now: float, proposals: List[str], reason: str, accept_flags: List[str] = (), adjust: Optional[List[dict]] = None):
        if self.state != "open":
            raise SwarmError(f"The round is {self.state}.", None, "Merge while it is open.")
        ps = self._mine(principal, proposals)
        if any(m.state == "pending" and set(m.proposals) & set(proposals) for m in self.merges.values()):
            raise SwarmError("A proposal is in a merge waiting for approval already.", None, "Let that be decided first.")
        stale = {p.id: why for p in ps for why in [self._stale(p)] if why}
        if stale:
            for i in stale:
                self.proposals[i].state = "stale"
                self._back(self.tasks[self.proposals[i].task], f"stale: {stale[i]} answers differently now")
            return {"merged": False, "stale": stale}
        flagged = [p.id for p in ps if p.flags and p.id not in accept_flags]
        if flagged:
            raise SwarmError(f"{', '.join(flagged)} went over the round's limit.", flagged, "Look at each, then name it in accept_flags or return it.")
        changed = {}
        if adjust:
            by_cube: Dict[str, list] = {}
            for a in adjust:
                by_cube.setdefault(a["cube"], []).append({"cell": a["cell"], "value": a["value"]})

            def write(sb):
                for cube, cells in by_cube.items():
                    self.api.write_cells(sandbox="#swarm", cube=cube, cells=cells)
                return {k: w.value for k, w in sb.writes.items()}
            changed = self._at(self.api._build({}), self.api.version, write)
            self._allowed(changed, [self.tasks[p.task] for p in ps])
        m = Merge(f"m{len(self.merges) + 1}", principal, list(proposals), changed, reason)
        if changed:  # the manager wrote part of it, so somebody else approves it
            self.merges[m.id] = m
            return {"merged": False, "waiting": m.id, "adjusted": len(changed)}
        return self._commit(m)

    def _approve_merge(self, principal: str, now: float, merge: str):
        m = self.merges.get(merge)
        if m is None or m.state != "pending":
            raise SwarmError(f"{merge!r} is not a merge waiting for approval.", None, "Pick one that is.")
        if m.manager == principal:
            raise SwarmError("Nobody approves their own merge.", None, "Another principal must.")
        stale = [i for i in m.proposals if self._stale(self.proposals[i])]
        if stale:
            m.state = "dropped"
            for i in stale:
                self.proposals[i].state = "stale"
                self._back(self.tasks[self.proposals[i].task], "stale")
            return {"merged": False, "stale": stale}
        return self._commit(m)

    def _commit(self, m: Merge):
        writes: Dict[Tuple[str, tuple], object] = {}
        for i in m.proposals:
            writes.update(self.proposals[i].cells)
        writes.update(m.adjust)
        sid = self.api.create_sandbox(name=m.id)["context"]["state"].split()[1]
        try:
            by_cube: Dict[str, list] = {}
            for (cube, coord), v in writes.items():
                by_cube.setdefault(cube, []).append({"cell": self.api._cube(cube).names(coord), "value": "" if v is None else v})
            for cube, cells in by_cube.items():
                for k in range(0, len(cells), 1000):
                    self.api.write_cells(sandbox=sid, cube=cube, cells=cells[k:k + 1000], op_id=f"{m.id}/{cube}/{k}")
            self.api.commit_sandbox(sid)
        except NiisaError:
            if sid in self.api.sandboxes:
                self.api.discard_sandbox(sid)
            raise
        m.state, m.version = "committed", self.api.version
        self.merges[m.id] = m
        for i in m.proposals:
            p = self.proposals[i]
            p.state, p.merged = "accepted", m.version
            self.tasks[p.task].state = "accepted"
        again = self._recheck()
        if not any(t.wave == self.wave and t.state != "accepted" for t in self.tasks.values()) or again:
            self._next_wave()
        return {"merged": True, "merge": m.id, "version": m.version, "cells": len(writes), "again": again}

    def _recheck(self) -> List[str]:
        """Accepted tasks of later waves that read what has now changed run again."""
        again = []
        for t in self.tasks.values():
            if t.state == "accepted" and t.proposal and self._stale(self.proposals[t.proposal]):
                self.proposals[t.proposal].state = "stale"
                t.tries = 0
                t.state = "waiting"
                t.notes.append("what it read has changed since")
                t.proposal, t.worker, t.reads = None, None, []
                again.append(t.id)
        return again

    def _reopen_task(self, principal: str, now: float, task: str, reason: str):
        t = self.tasks.get(task)
        if t is None or t.state not in ("accepted", "failed"):
            raise SwarmError(f"{task!r} is not an accepted or failed task.", [x.id for x in self.tasks.values() if x.state in ("accepted", "failed")], "Pick one that is.")
        t.notes.append(reason)
        t.state, t.worker, t.proposal, t.reads, t.tries = "waiting", None, None, [], 0
        self.state, self.recommended, self.approved = "open", None, None
        self._next_wave()
        return {"task": t.id, "wave": self.wave}

    # ----- approval -----------------------------------------------------------------------------
    def _content(self) -> dict:
        doc = json.dumps(self.api.document, sort_keys=True, default=str)
        cells = json.dumps(sorted((c, list(k), str(v)) for c, d in self.api._base_inputs().items() for k, v in d.items()), default=str) if hasattr(self.api, "_base_inputs") else ""
        return {"version": self.api.version, "digest": hashlib.sha256((doc + cells).encode()).hexdigest()}

    def _recommend(self, principal: str, now: float, reason: str):
        if self.state != "open":
            raise SwarmError(f"The round is {self.state}.", None, "Recommend an open round.")
        left = [t.id for t in self.tasks.values() if t.state != "accepted"]
        if left:
            raise SwarmError(f"{len(left)} tasks are not accepted.", left[:5], "Finish, or reopen and finish, each task.")
        if any(m.state == "pending" for m in self.merges.values()):
            raise SwarmError("A merge waits for approval.", None, "Decide it first.")
        self.state, self.recommended = "recommended", {**self._content(), "by": principal, "reason": reason}
        return dict(self.recommended)

    def _approve(self, principal: str, now: float, version: int, digest: str):
        if self.state != "recommended":
            raise SwarmError(f"The round is {self.state}, not recommended.", None, "The controller recommends first.")
        is_now = self._content()
        if (version, digest) != (is_now["version"], is_now["digest"]) or is_now["digest"] != self.recommended["digest"] or is_now["version"] != self.recommended["version"]:
            self.state, self.recommended = "open", None
            return {"approved": False, "problem": "The plan changed after it was recommended.", "version": is_now["version"]}
        self.state, self.approved = "approved", {**is_now, "by": principal}
        return {"approved": True, "version": version}

    def _return_round(self, principal: str, now: float, reason: str):
        if self.state != "recommended":
            raise SwarmError(f"The round is {self.state}.", None, "Return a recommended round.")
        self.state, self.recommended = "open", None
        return {"state": "open", "reason": reason}

    def _freeze(self, principal: str, now: float):
        self.frozen = True
        return {"frozen": True}

    def _thaw(self, principal: str, now: float):
        self.frozen = False
        for t in self.tasks.values():  # time spent frozen does not count against a lease
            if t.state == "claimed":
                t.lease_end = max(t.lease_end, now + self.lease)
        return {"frozen": False}

    def _status(self, principal: str, now: float):
        count: Dict[str, int] = {}
        for t in self.tasks.values():
            count[t.state] = count.get(t.state, 0) + 1
        return {"state": self.state, "frozen": self.frozen, "wave": self.wave, "version": self.api.version, "tasks": count,
                "waiting_for_review": [p.id for p in self.proposals.values() if p.state == "submitted"],
                "waiting_for_approval": [m.id for m in self.merges.values() if m.state == "pending"]}
