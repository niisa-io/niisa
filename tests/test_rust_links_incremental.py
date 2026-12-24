# SPDX-License-Identifier: AGPL-3.0-only
"""Incremental link updates (docs/links-incremental.md): a random run of changes to a link's
source, with NIISA_LINK_VERIFY=1 so the server compares every cached read with a full read and
stops on any difference; at the end the link cube must equal what a restarted server's full fill
gives. HR's Payroll feeds Gearshop's Payroll Link: a rule (Gross Salary = FTE x an Employee
attribute), a pinned measure, Employee and Cost Centre summed at their tops, and Month mapped by
two text attributes, so attribute changes move cells between the link's cells."""

from __future__ import annotations

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_links_4b5 import folder
from test_rust_socket import Client

VERSIONS = ["Actual", "Budget", "Forecast"]
MONTHS = ["Jul-26", "Aug-26", "Jan-27"]
EMPLOYEES = ["E1", "E2"]
CCS = ["CC1", "CC2"]


def serve(binary, root, limit=None):
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    env = {**os.environ, "NIISA_LINK_VERIFY": "1", **({"NIISA_LINK_UPDATE_LIMIT": str(limit)} if limit is not None else {})}
    proc = subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
    return proc, Client(binary, sock, wait=60)


def link_cells(c):
    csv = c.call("export", {"model": "Gearshop", "what": "cube", "name": "Payroll Link"})["content"]
    return sorted(csv.splitlines()[1:])


def stop(proc, c):
    c.close()
    proc.terminate()
    proc.wait(30)


# limit: how many changed cells the link reads before it reads in full (None: the server's own,
# far above this model; 3: both paths, and changes the link does not read, which must not count).
@pytest.mark.parametrize("seed,limit", [(1, None), (2, None), (3, None), (4, 3), (5, 3), (6, 1)])
def test_random_changes_keep_the_link_exact(binary, tmp_path, seed, limit):  # noqa: F811
    root, _ = folder(tmp_path)
    rng = random.Random(seed)
    employees = list(EMPLOYEES)
    proc, c = serve(binary, root, limit)
    versions_done = []
    try:
        def fte():
            return {"cell": {"Version": rng.choice(VERSIONS), "Month": rng.choice(MONTHS), "Employee": rng.choice(employees),
                             "Cost Centre": rng.choice(CCS), "Payroll Measure": "FTE"},
                    "value": rng.choice(["1", "0.5", "2", "0", "0.25", "3"])}

        def commit(sb):
            r = c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
            versions_done.append(r["version"])

        for step in range(150):
            op = rng.randrange(11)
            if op <= 2:  # direct writes
                r = c.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte() for _ in range(rng.randint(1, 4))]})
                if r.get("committed_version"):
                    versions_done.append(r["committed_version"])
            elif op == 3:  # a sandbox: writes, then commit or discard
                sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
                c.call("write_cells", {"model": "HR", "sandbox": sb, "cube": "Payroll", "cells": [fte() for _ in range(rng.randint(1, 5))]})
                if rng.random() < 0.8:
                    commit(sb)
                else:
                    c.call("discard_sandbox", {"model": "HR", "sandbox": sb})
            elif op == 4:  # a spread onto a total
                sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
                cell = {"Version": rng.choice(VERSIONS), "Month": rng.choice(MONTHS), "Employee": "All Employees",
                        "Cost Centre": rng.choice(CCS + ["All Cost Centres"]), "Payroll Measure": "FTE"}
                c.call("write_cells", {"model": "HR", "sandbox": sb, "cube": "Payroll", "spread": "equal",
                                       "cells": [{"cell": cell, "value": str(rng.randint(1, 9))}]})
                commit(sb)
            elif op == 5:  # a salary: the rule moves Gross Salary
                c.call("write_cells", {"model": "HR", "cube": "#_Employee", "cells": [
                    {"cell": {"Employee": rng.choice(employees), "#_Employee_": "Monthly Salary"}, "value": str(rng.choice([1000, 2500, 4000, 0]))}]})
            elif op == 6:  # a month's Year or Month attribute: cells move between the link's cells
                attr = rng.choice(["Year", "Month"])
                value = rng.choice(["2026", "2027"]) if attr == "Year" else rng.choice(["Jul", "Aug", "Jan"])
                c.call("write_cells", {"model": "HR", "cube": "#_Month", "cells": [
                    {"cell": {"Month": rng.choice(MONTHS), "#_Month_": attr}, "value": value}]})
            elif op == 7 and versions_done:  # undo an earlier commit
                v = rng.choice(versions_done)
                sb = c.call("create_sandbox", {"model": "HR", "revert_version": v})["sandbox"]
                commit(sb)
                versions_done.pop()  # an undo cannot itself be undone (Dec 5)
            elif op == 8:  # an empty commit
                sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
                commit(sb)
            elif op == 9 and rng.random() < 0.3 and len(employees) < 5:  # a structure change: a new employee
                name = f"E{len(employees) + 1}"
                sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
                c.call("add_elements", {"model": "HR", "sandbox": sb, "dimension": "Employee", "elements": [name], "under": "All Employees"})
                commit(sb)
                employees.append(name)
            elif op == 10:  # Dec 9: labels only, a reorder or a description: the link keeps its cache
                sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
                a, b = rng.sample(employees, 2)
                c.call("move_element", {"model": "HR", "sandbox": sb, "dimension": "Employee", "element": a, "from": "All Employees", "to": "All Employees", "before": b})
                if rng.random() < 0.5:
                    c.call("set_metadata", {"model": "HR", "sandbox": sb, "dimension": "Employee", "element": a, "description": f"step {step}"})
                commit(sb)
            assert proc.poll() is None, proc.stderr.read()  # verify mode stops the server on a difference
        before = link_cells(c)
        assert before, "the run left the link empty: nothing was tested"
        stop(proc, c)
        proc, c = serve(binary, root)  # a fresh server fills the link in full
        assert link_cells(c) == before
        stop(proc, c)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(30)


def test_renames_keep_the_link_exact(binary, tmp_path):  # noqa: F811
    """Dec 10: a renames-only commit no longer reads a link in full when the link sums the renamed
    dimension (Employee, Cost Centre) or maps it through attributes (Month): its rows do not name
    those elements. A rename in a dimension it maps by name (Version: Budget) still reads it again:
    the renamed version has no element in the reader, so its cells leave the link. Every cached read
    is compared with a full one (NIISA_LINK_VERIFY), and the cube with a fresh server's fill."""
    root, _ = folder(tmp_path)
    proc, c = serve(binary, root)
    try:
        cells = [{"cell": {"Version": v, "Month": m, "Employee": e, "Cost Centre": cc, "Payroll Measure": "FTE"}, "value": str(1 + i % 3)}
                 for i, (v, m, e, cc) in enumerate((v, m, e, cc) for v in VERSIONS for m in MONTHS for e in EMPLOYEES for cc in CCS)]
        c.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": cells})
        c.call("write_cells", {"model": "HR", "cube": "#_Employee", "cells": [
            {"cell": {"Employee": e, "#_Employee_": "Monthly Salary"}, "value": "1000"} for e in EMPLOYEES]})
        start = link_cells(c)
        assert start
        renames = [("Employee", "E1", "Erin"), ("Cost Centre", "CC2", "Workshop"), ("Month", "Aug-26", "August 26"),
                   ("Employee", "All Employees", "Staff")]
        for dim, old, new in renames:
            sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
            c.call("rename", {"model": "HR", "sandbox": sb, "kind": "element", "dimension": dim, "from": old, "to": new})
            c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
            assert link_cells(c) == start, (dim, old)
            c.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [
                {"cell": {"Version": "Budget", "Month": "August 26", "Employee": "Erin", "Cost Centre": "Workshop", "Payroll Measure": "FTE"}, "value": "4"}]}) \
                if dim == "Month" else None
            start = link_cells(c)
        sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
        c.call("rename", {"model": "HR", "sandbox": sb, "kind": "element", "dimension": "Version", "from": "Budget", "to": "Plan"})
        c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
        after = link_cells(c)
        assert after != start and not any(line.startswith("Budget,") for line in after) and after, after
        assert proc.poll() is None, proc.stderr.read()  # verify mode stops the server on a difference
        stop(proc, c)
        proc, c = serve(binary, root)
        assert link_cells(c) == after
        stop(proc, c)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(30)


def test_structure_commit_keeps_the_link_cache(binary, tmp_path):  # noqa: F811
    """Dec 11: a structure commit that leaves the link's cube as it was (a new employee, a new cost
    centre: empty elements under the tops the link sums) carries the link's cache to the new
    engine (links.rs link_carry) instead of reading the cube in full again (10 to 11 s at full
    size); the writes after it, the new elements included, update the carried cache. A commit that
    changes the cube's cells (a delete of an employee holding FTE) reads in full. Every cached read
    is compared with a full one (NIISA_LINK_VERIFY), and the cube with a fresh server's fill."""
    root, _ = folder(tmp_path)
    log = tmp_path / "server.err"
    sock = Path(tempfile.mkdtemp(prefix="niisa")) / "s.sock"
    env = {**os.environ, "NIISA_LINK_VERIFY": "1", "NIISA_DERIVE_LOG": "1"}
    proc = subprocess.Popen([str(binary), "serve", str(root), "--models", "--socket", str(sock)], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=open(log, "w"), text=True, env=env)
    c = Client(binary, sock, wait=60)
    try:
        def fte(v, m, e, cc, x):
            return {"cell": {"Version": v, "Month": m, "Employee": e, "Cost Centre": cc, "Payroll Measure": "FTE"}, "value": x}

        c.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [
            fte(v, m, e, cc, str(1 + i % 3)) for i, (v, m, e, cc) in enumerate((v, m, e, cc) for v in VERSIONS for m in MONTHS for e in EMPLOYEES for cc in CCS)]})
        c.call("write_cells", {"model": "HR", "cube": "#_Employee", "cells": [
            {"cell": {"Employee": e, "#_Employee_": "Monthly Salary"}, "value": "1000"} for e in EMPLOYEES + ["E3"] if e != "E3"]})
        start = link_cells(c)
        assert start
        for dim, name, under in [("Employee", "E3", "All Employees"), ("Cost Centre", "CC3", "All Cost Centres")]:
            sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
            c.call("add_elements", {"model": "HR", "sandbox": sb, "dimension": dim, "elements": [name], "under": under})
            c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
            assert link_cells(c) == start, dim  # empty elements: the link holds the same cells
        carried = log.read_text().count("link: Payroll Link carried over the structure commit")
        # (an add that widens a dimension's keys lays the store out anew: that one reads in full)
        assert carried >= 1, log.read_text()[-3000:]
        # writes at the new elements update the carried cache
        c.call("write_cells", {"model": "HR", "cube": "#_Employee", "cells": [{"cell": {"Employee": "E3", "#_Employee_": "Monthly Salary"}, "value": "2500"}]})
        c.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jul-26", "E3", "CC3", "2"), fte("Actual", "Aug-26", "E1", "CC3", "1")]})
        moved = link_cells(c)
        assert moved != start
        # a delete of an employee holding FTE changes the cube's cells: read in full, still exact
        sb = c.call("create_sandbox", {"model": "HR"})["sandbox"]
        c.call("delete_element", {"model": "HR", "sandbox": sb, "dimension": "Employee", "element": "E2"})
        c.call("commit_sandbox", {"model": "HR", "sandbox": sb})
        after = link_cells(c)
        assert after != moved
        assert log.read_text().count("carried over the structure commit") == carried, "a commit that changed the cube carried the cache"
        c.call("write_cells", {"model": "HR", "cube": "Payroll", "cells": [fte("Budget", "Jan-27", "E1", "CC1", "3")]})
        after = link_cells(c)
        assert proc.poll() is None, log.read_text()[-3000:]  # verify mode stops the server on a difference
        stop(proc, c)
        proc, c = serve(binary, root)
        assert link_cells(c) == after
        stop(proc, c)
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(30)
