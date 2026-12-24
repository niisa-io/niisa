# SPDX-License-Identifier: AGPL-3.0-only
"""Swarm rounds, prototype (docs/swarm-design.md): nobody writes outside a claim by any route,
nothing is lost or applied twice, stale work runs again, and only people unfreeze and approve."""

from __future__ import annotations

import random
from decimal import Decimal

import pytest

from conftest import build
from niisa_ref.api import DATA_OPERATIONS, OPERATIONS, STRUCTURE_OPERATIONS, Api
from niisa_ref.errors import NiisaError
from niisa_ref.swarm import MAY, READS, Swarm, SwarmError

PEOPLE = {"hana": "human", "ctl": "controller", "ma": "manager", "mb": "manager", **{f"w{i}": "worker" for i in range(1, 6)}}
AT = {"Time": "Jan", "Scenario": "Actual", "Measure": "Local Amt"}
AU = {"Entity": "AU01", "Currency": "AUD", **AT}
NZ = {"Entity": "NZ01", "Currency": "NZD", **AT}
TASKS = [
    {"id": "au", "wave": 1, "manager": "ma", "cube": "Finance", "where": {"Entity": "AU01", "Account": "Revenue"}},
    {"id": "nz", "wave": 1, "manager": "mb", "cube": "Finance", "where": {"Entity": "NZ01", "Account": "Revenue"}},
    {"id": "opex", "wave": 2, "manager": "ma", "cube": "Finance", "where": {"Account": "Salaries"}},
]
FROZEN = [{"cube": "FX", "where": {}}]


def new_api():
    model, ev = build()
    return Api(model, {c: dict(ev.states[c].inputs) for c in model.cubes})


@pytest.fixture
def s():
    s = Swarm(new_api(), PEOPLE, lease=100)
    s.call("ctl", "open_round", 0, tasks=TASKS, frozen=FROZEN, limit=0.5)
    return s


def cell(account="Sales", dept="Sales Dept", at=AU):
    return {"Account": account, "Department": dept, **at}


def put(value, **kw):
    return [{"cell": cell(**kw), "value": value}]


def inputs(api):
    return {(c, k): v for c, d in api._base_inputs().items() for k, v in d.items() if v is not None}


def base(s, **kw):
    return s.api.read_cells("Finance", [cell(**kw)])["cells"][0]["value"]


def wave_one(s):
    s.call("w1", "claim", 1)
    s.call("w2", "claim", 1)
    a = s.call("w1", "submit", 2, cells=put("1100"), reason="growth")["proposal"]
    b = s.call("w2", "submit", 2, cells=put("1200", at=NZ), reason="growth")["proposal"]
    return a, b


# ----- one round, start to finish ------------------------------------------------------------
def test_a_round(s):
    a, b = wave_one(s)
    assert base(s) == "1000.00"  # a proposal changes nothing
    assert s.call("ma", "merge", 3, proposals=[a], reason="ok")["merged"]
    assert s.call("w3", "claim", 3) == {"task": None}  # the second wave waits for the first
    assert s.call("mb", "merge", 4, proposals=[b], reason="ok") == {"merged": True, "merge": "m2", "version": 2, "cells": 1, "again": []}
    got = s.call("w3", "claim", 5)
    assert (got["task"], got["version"]) == ("opex", 2)
    seen = s.call("w3", "read_cells", 6, cube="Finance", cells=[cell()])
    assert seen["cells"][0]["value"] == "1100.00" and seen["context"] == {"state": "version 2"}
    with pytest.raises(SwarmError, match="not accepted"):
        s.call("ctl", "recommend", 6, reason="done")
    p = s.call("w3", "submit", 7, cells=put("210", account="Salaries"), reason="review")["proposal"]
    s.call("ma", "merge", 8, proposals=[p], reason="ok")
    r = s.call("ctl", "recommend", 9, reason="done")
    assert s.call("hana", "approve", 10, version=r["version"], digest=r["digest"]) == {"approved": True, "version": 3}
    assert (base(s), base(s, at=NZ), base(s, account="Salaries")) == ("1100.00", "1200.00", "210.00")


# ----- nobody writes outside a claim, by any route -------------------------------------------
def test_workers_reach_no_other_operation(s):
    s.call("w1", "claim", 1)
    before = inputs(s.api)
    for op in OPERATIONS + STRUCTURE_OPERATIONS + DATA_OPERATIONS + ["copy_slice", "create_model", "batch", "merge", "approve_merge", "approve", "thaw", "freeze", "open_round", "recommend", "_submit", "api", "replay"]:
        if op not in MAY["worker"]:
            with pytest.raises(SwarmError, match="may not"):
                s.call("w1", op, 2)
    assert inputs(s.api) == before and not s.api.sandboxes


@pytest.mark.parametrize("cells,extra", [
    (put("5", at=NZ), {}),  # another task's entity
    (put("5", account="Materials"), {}),  # another account
    (put("5", account="EBITDA", dept="All Departments"), {"spread": "proportional"}),  # a total whose leaves run outside
    (put("5", at={**AU, "Entity": "Group", "Currency": "All Currencies"}), {"spread": "equal"}),
    (put("2", account="Opex", dept="All Departments"), {"spread": "proportional", "mode": "scale"}),
    (put("5") + put("5", at=NZ), {}),  # one inside, one outside: none of it
])
def test_a_proposal_outside_the_scope_is_refused(s, cells, extra):
    s.call("w1", "claim", 1)
    before = inputs(s.api)
    with pytest.raises(NiisaError):
        s.call("w1", "submit", 2, cells=cells, reason="x", **extra)
    assert inputs(s.api) == before and not s.proposals and not s.api.sandboxes
    assert s.call("w1", "submit", 3, cells=put("5"), reason="x")["cells"] == 1  # the lease still stands


def test_spreads_inside_the_scope_work(s):
    s.call("w1", "claim", 1)
    p = s.call("w1", "submit", 2, cells=put("3000", account="Revenue", dept="All Departments"), reason="x", spread="proportional")
    assert p["cells"] == 2
    s.call("ma", "merge", 3, proposals=[p["proposal"]], reason="ok", accept_flags=[p["proposal"]])
    assert base(s, account="Revenue", dept="All Departments") == "3000.00" and base(s, at=NZ) == "1000.33"


def test_random_proposals_never_leave_the_scope():
    rng = random.Random(3)
    accounts = ["Sales", "Sales", "Sales", "Services", "Materials", "Salaries", "Revenue", "Opex", "Gross Margin"]
    depts = ["Sales Dept", "Ops", "Corporate", "All Departments", "Front Office"]
    took = 0
    for _ in range(250):
        s = Swarm(new_api(), PEOPLE)
        s.call("ctl", "open_round", 0, tasks=TASKS[:2], frozen=FROZEN + [{"cube": "Finance", "where": {"Account": "Services"}}])
        s.call("w1", "claim", 1)
        start = inputs(s.api)
        cells = [{"cell": {"Account": rng.choice(accounts), "Department": rng.choice(depts), "Entity": rng.choice(["AU01", "AU01", "NZ01", "Group"]),
                           "Currency": rng.choice(["AUD", "NZD", "All Currencies"]), "Time": rng.choice(["Jan", "Jan", "Feb", "FY"]), "Scenario": "Actual",
                           "Measure": rng.choice(["Local Amt", "Local Amt", "Reporting Amt"])}, "value": str(rng.randrange(1, 900))} for _ in range(rng.choice([1, 1, 2]))]
        try:
            p = s.call("w1", "submit", 2, cells=cells, reason="x", spread=rng.choice([None, "equal", "proportional", "repeat"]), mode=rng.choice(["set", "add", "scale"]))
            s.call("ma", "merge", 3, proposals=[p["proposal"]], reason="x", accept_flags=[p["proposal"]])
            took += 1
        except NiisaError:
            pass
        c = s.api._cube("Finance")
        for k in {k for k in start.keys() | inputs(s.api).keys() if start.get(k) != inputs(s.api).get(k)}:
            n = c.names(k[1])
            assert k[0] == "Finance" and n["Entity"] == "AU01" and n["Account"] == "Sales", n
    assert took > 10  # the test means nothing if all were refused


def test_frozen_slices_hold_for_managers_too(s):
    s.tasks["au"].cube, s.tasks["au"].where = "FX", {}  # even a scope that covers it
    s.call("w1", "claim", 1)
    with pytest.raises(SwarmError, match="frozen during the round"):
        s.call("w1", "submit", 2, cells=[{"cell": {"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}, "value": "0.6"}], reason="x")


def test_scopes_of_a_wave_may_not_overlap():
    s = Swarm(new_api(), PEOPLE)
    with pytest.raises(SwarmError, match="same cells"):
        s.call("ctl", "open_round", 0, tasks=TASKS[:2] + [{"id": "all", "manager": "ma", "cube": "Finance", "where": {"Account": "Gross Margin"}}])
    assert s.state == "none" and not s.log


# ----- leases, retries, deaths -----------------------------------------------------------------
def test_a_dead_workers_task_goes_to_another_and_its_late_proposal_is_refused(s):
    assert s.call("w1", "claim", 1)["task"] == "au"
    assert s.call("w2", "claim", 102)["task"] == "au"
    with pytest.raises(SwarmError, match="holds no task"):
        s.call("w1", "submit", 103, cells=put("1"), reason="late")
    assert s.call("w2", "submit", 104, cells=put("1100"), reason="x")["proposal"] == "p1"


def test_reads_renew_a_lease_and_need_one(s):
    with pytest.raises(SwarmError, match="under a task's lease"):
        s.call("w1", "read_cells", 1, cube="Finance", cells=[cell()])
    s.call("w1", "claim", 1)
    for t in (90, 180, 270):
        s.call("w1", "read_cells", t, cube="Finance", cells=[cell()])
    assert s.call("w1", "submit", 360, cells=put("1100"), reason="x")["proposal"] == "p1"


def test_three_tries_then_failed_until_reopened(s):
    for t in (1, 102, 203):
        assert s.call("w1", "claim", t)["task"] == "au"
    s.call("w2", "claim", 304)
    assert s.tasks["au"].state == "failed"
    s.call("hana", "reopen_task", 305, task="au", reason="try again")
    assert s.call("w3", "claim", 306)["task"] == "au"


def test_a_retried_call_applies_once(s):
    s.call("w1", "claim", 1, op_id="c")
    assert s.call("w1", "claim", 2, op_id="c")["task"] == "au"
    first = s.call("w1", "submit", 3, cells=put("1100"), reason="x", op_id="s")
    assert s.call("w1", "submit", 4, cells=put("1100"), reason="x", op_id="s") == first and len(s.proposals) == 1
    with pytest.raises(SwarmError, match="different call"):
        s.call("w1", "submit", 5, cells=put("1"), reason="x", op_id="s")
    done = s.call("ma", "merge", 6, proposals=["p1"], reason="ok", op_id="m")
    assert s.call("ma", "merge", 7, proposals=["p1"], reason="ok", op_id="m") == done and s.api.version == 1


# ----- versions and stale work -------------------------------------------------------------------
def test_a_version_does_not_move_and_siblings_do_not_make_each_other_stale(s):
    s.call("w1", "claim", 1)
    s.call("w2", "claim", 1)
    group = {"cube": "Finance", "cells": [{"Account": "EBITDA", "Time": "Jan", "Scenario": "Actual", "Measure": "Reporting Amt"}]}
    was = s.call("w2", "read_cells", 2, **group)["cells"][0]["value"]
    p = s.call("w1", "submit", 3, cells=put("1100"), reason="x")["proposal"]
    s.call("ma", "merge", 4, proposals=[p], reason="ok")
    assert s.call("w2", "read_cells", 5, **group)["cells"][0]["value"] == was
    assert s.api.read_cells(**group)["cells"][0]["value"] != was
    q = s.call("w2", "submit", 6, cells=put("1200", at=NZ), reason="x")["proposal"]
    assert s.call("mb", "merge", 7, proposals=[q], reason="ok")["merged"]


@pytest.mark.parametrize("read,write,stale", [
    ("Reporting Amt", "FX", True),  # through a rule: the rate behind the amount it saw
    ("Local Amt", "FX", False),  # what it saw does not depend on the rate
])
def test_a_change_behind_what_was_read_makes_it_stale(s, read, write, stale):
    s.call("w1", "claim", 1)
    s.call("w2", "claim", 1)
    s.call("w2", "read_cells", 2, cube="Finance", cells=[cell(at={**NZ, "Measure": read})])
    q = s.call("w2", "submit", 3, cells=put("1200", at=NZ), reason="x")["proposal"]
    s.api.write_cells(cube="FX", cells=[{"cell": {"Currency": "NZD", "Time": "Jan", "FX Measure": "Rate"}, "value": "0.7"}])  # outside the round
    got = s.call("mb", "merge", 4, proposals=[q], reason="ok")
    assert got["merged"] is not stale
    if stale:
        assert list(got["stale"]) == [q] and s.tasks["nz"].state == "ready" and base(s, at=NZ) == "1000.33"
        assert "answers differently" in s.call("w3", "claim", 5)["earlier"][-1]


def test_reopening_runs_again_only_what_read_it(s):
    a, b = wave_one(s)
    s.call("ma", "merge", 3, proposals=[a], reason="ok")
    s.call("mb", "merge", 4, proposals=[b], reason="ok")
    s.tasks["opex"].where = {"Account": "Salaries", "Entity": "AU01"}
    s.call("w3", "claim", 5)
    s.call("w3", "read_cells", 6, cube="Finance", cells=[cell()])  # AU sales, not NZ
    p = s.call("w3", "submit", 7, cells=put("210", account="Salaries"), reason="x")["proposal"]
    s.call("ma", "merge", 8, proposals=[p], reason="ok")
    s.call("ctl", "reopen_task", 9, task="nz", reason="look again")
    s.call("w2", "claim", 10)
    q = s.call("w2", "submit", 11, cells=put("1250", at=NZ), reason="x")["proposal"]
    assert s.call("mb", "merge", 12, proposals=[q], reason="ok")["again"] == []
    s.call("ctl", "reopen_task", 13, task="au", reason="look again")
    s.call("w1", "claim", 14)
    q = s.call("w1", "submit", 15, cells=put("1150"), reason="x")["proposal"]
    assert s.call("ma", "merge", 16, proposals=[q], reason="ok")["again"] == ["opex"]
    assert s.call("w4", "claim", 17)["task"] == "opex"


# ----- who may do what ---------------------------------------------------------------------------
def test_limits_need_a_manager_and_areas_hold(s):
    s.call("w1", "claim", 1)
    p = s.call("w1", "submit", 2, cells=put("1600"), reason="x")
    assert len(p["flags"]) == 1
    with pytest.raises(SwarmError, match="over the round's limit"):
        s.call("ma", "merge", 3, proposals=["p1"], reason="ok")
    with pytest.raises(SwarmError, match="another manager"):
        s.call("mb", "merge", 3, proposals=["p1"], reason="ok", accept_flags=["p1"])
    assert s.call("ma", "merge", 4, proposals=["p1"], reason="looked", accept_flags=["p1"])["merged"]


def test_a_managers_own_change_waits_for_somebody_else(s):
    s.call("w1", "claim", 1)
    s.call("w1", "submit", 2, cells=put("1100"), reason="x")
    with pytest.raises(SwarmError, match="outside"):
        s.call("ma", "merge", 3, proposals=["p1"], reason="x", adjust=[{"cube": "Finance", "cell": cell(at=NZ), "value": "1"}])
    got = s.call("ma", "merge", 3, proposals=["p1"], reason="x", adjust=[{"cube": "Finance", "cell": cell(), "value": "1090"}])
    assert got["waiting"] == "m1" and base(s) == "1000.00"
    with pytest.raises(SwarmError, match="may not"):
        s.call("ma", "approve_merge", 4, merge="m1")
    assert s.call("ctl", "approve_merge", 5, merge="m1")["merged"] and base(s) == "1090.00"


def test_only_a_human_thaws_and_approves(s):
    s.call("w1", "claim", 1)
    s.call("ctl", "freeze", 2)
    for who, op, args in [("w1", "submit", {"cells": put("1"), "reason": "x"}), ("w2", "claim", {}), ("ma", "merge", {"proposals": ["p1"], "reason": "x"}), ("ctl", "recommend", {"reason": "x"}), ("hana", "reopen_task", {"task": "au", "reason": "x"})]:
        with pytest.raises(SwarmError, match="frozen"):
            s.call(who, op, 3, **args)
    for who in PEOPLE:
        if PEOPLE[who] != "human":
            for op in ("thaw", "approve"):
                with pytest.raises(SwarmError, match="may not"):
                    s.call(who, op, 4)
    s.call("w1", "read_cells", 50, cube="Finance", cells=[cell()])  # reading goes on
    s.call("hana", "thaw", 5000)
    assert s.call("w1", "submit", 5001, cells=put("1100"), reason="x")["proposal"] == "p1"  # frozen time is not counted


def test_approval_is_of_exactly_what_was_recommended():
    s = Swarm(new_api(), PEOPLE)
    s.call("ctl", "open_round", 0, tasks=TASKS[:1])
    s.call("w1", "claim", 1)
    s.call("w1", "submit", 2, cells=put("1100"), reason="x")
    s.call("ma", "merge", 3, proposals=["p1"], reason="ok")
    r = s.call("ctl", "recommend", 4, reason="done")
    s.api.write_cells(cube="Finance", cells=put("1"))  # a commit the round did not make
    assert s.call("hana", "approve", 5, version=r["version"], digest=r["digest"])["approved"] is False and s.state == "open"
    r = s.call("ctl", "recommend", 6, reason="done")
    assert s.call("hana", "approve", 7, version=r["version"], digest="other")["approved"] is False


def test_a_merge_is_all_or_nothing(s, monkeypatch):
    a, b = wave_one(s)
    s.tasks["nz"].manager = "ma"
    before, real = inputs(s.api), s.api.commit_sandbox

    def broken(sid):
        raise NiisaError("no") if False else SwarmError("the commit failed", None, "")
    monkeypatch.setattr(s.api, "commit_sandbox", broken)
    with pytest.raises(SwarmError, match="commit failed"):
        s.call("ma", "merge", 3, proposals=[a, b], reason="ok")
    assert inputs(s.api) == before and not s.api.sandboxes and s.proposals[a].state == s.proposals[b].state == "submitted"
    monkeypatch.setattr(s.api, "commit_sandbox", real)
    assert s.call("ma", "merge", 4, proposals=[a, b], reason="ok")["cells"] == 2 and s.api.version == 1


def test_a_changed_plan_cannot_be_approved_by_naming_its_new_content():
    s = Swarm(new_api(), PEOPLE)
    s.call("ctl", "open_round", 0, tasks=TASKS[:1])
    s.call("w1", "claim", 1)
    s.call("w1", "submit", 2, cells=put("1100"), reason="x")
    s.call("ma", "merge", 3, proposals=["p1"], reason="ok")
    s.call("ctl", "recommend", 4, reason="done")
    s.api.write_cells(cube="Finance", cells=put("1"))
    now = s._content()  # nobody recommended this
    assert s.call("hana", "approve", 5, **now)["approved"] is False


def test_a_proposal_is_merged_once(s):
    a, b = wave_one(s)
    s.call("ma", "merge", 3, proposals=[a], reason="ok")
    with pytest.raises(SwarmError, match="not a proposal waiting"):
        s.call("ma", "merge", 4, proposals=[a], reason="again")
    with pytest.raises(SwarmError, match="once"):
        s.call("mb", "merge", 4, proposals=[b, b], reason="twice")
    assert s.api.version == 1


def test_explaining_a_cell_does_not_show_what_was_committed_later(s):
    s.call("w1", "claim", 1)
    s.api.write_cells(cube="Finance", cells=put("1234"))
    got = s.call("w1", "explain_cell", 2, cube="Finance", cell=cell())
    assert "1234" not in str(got) and "1234" in str(s.api.explain_cell("Finance", cell()))


def test_reopening_an_early_wave_holds_back_the_later_ones(s):
    a, b = wave_one(s)
    s.call("ma", "merge", 3, proposals=[a], reason="ok")
    s.call("mb", "merge", 4, proposals=[b], reason="ok")
    assert s.tasks["opex"].state == "ready"
    s.call("ctl", "reopen_task", 5, task="nz", reason="look again")
    assert s.call("w1", "claim", 6)["task"] == "nz"
    assert s.call("w2", "claim", 6) == {"task": None}
    p = s.call("w1", "submit", 7, cells=put("1300", at=NZ), reason="x")["proposal"]
    s.call("mb", "merge", 8, proposals=[p], reason="ok")
    got = s.call("w2", "claim", 9)
    assert (got["task"], got["version"]) == ("opex", 3)  # it reads the round as it now stands


# ----- random rounds against a simple model --------------------------------------------------------
@pytest.mark.parametrize("seed", range(12))
def test_random_rounds(seed):
    """Workers die, leases end, calls are retried, managers return, adjust and merge, rounds freeze;
    the base is the start plus each accepted proposal once, and a replay of the log agrees."""
    rng, now = random.Random(seed), 0.0
    tasks = [{"id": f"t{i}", "wave": 1 + i // 4, "manager": rng.choice(["ma", "mb"]), "cube": "Finance",
              "where": {"Entity": e, "Account": a, "Time": m}}
             for i, (e, a, m) in enumerate((e, a, m) for a in ("Sales", "Salaries") for e in ("AU01", "NZ01") for m in ("Jan", "Feb"))]
    s = Swarm(new_api(), PEOPLE, lease=20, tries=50)
    s.call("ctl", "open_round", now, tasks=tasks, frozen=FROZEN, limit=1.0)
    want = inputs(s.api)
    merged = set()

    def accept(answer):
        if answer.get("merged"):
            m = s.merges[answer["merge"]]
            for i in m.proposals:
                assert i not in merged
                merged.add(i)
                want.update(s.proposals[i].cells)
            want.update(m.adjust)
    for step in range(700):
        now += rng.random() * 3
        try:
            if s.frozen:
                s.call(rng.choice(list(PEOPLE)), rng.choice(["thaw", "claim", "status"]), now)
                continue
            kind = rng.random()
            w = f"w{rng.randrange(1, 6)}"
            if kind < .25:
                s.call(w, "claim", now)
            elif kind < .45:
                s.call(w, "read_cells", now, cube="Finance", cells=[{"Account": rng.choice(["EBITDA", "Sales"]), "Scenario": "Actual", "Measure": "Reporting Amt", "Time": "Jan"}])
            elif kind < .7:
                t = s._held(w, now)
                if t is None:
                    continue
                at = {"Account": t.where["Account"], "Entity": t.where["Entity"], "Time": t.where["Time"], "Department": rng.choice(["Ops", "Sales Dept"]),
                      "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt"}
                args = {"cells": [{"cell": at, "value": str(rng.randrange(1, 500))}], "reason": "x", "op_id": f"o{step}"}
                first = s.call(w, "submit", now, **args)
                if rng.random() < .4:
                    assert s.call(w, "submit", now, **args) == first
            elif kind < .93:
                who = rng.choice(["ma", "mb"])
                mine = [p.id for p in s.proposals.values() if p.state == "submitted" and s.tasks[p.task].manager == who]
                if not mine:
                    continue
                take = rng.sample(mine, rng.randrange(1, len(mine) + 1))
                if rng.random() < .15:
                    s.call(who, "return_proposal", now, proposal=take[0], reason="again")
                else:
                    adjust = None
                    if rng.random() < .2:
                        c, k = next(iter(s.proposals[take[0]].cells))
                        adjust = [{"cube": c, "cell": s.api._cube(c).names(k), "value": "7"}]
                    accept(s.call(who, "merge", now, proposals=take, reason="x", accept_flags=take, adjust=adjust))
            elif kind < .96:
                for m in [m.id for m in s.merges.values() if m.state == "pending"]:
                    accept(s.call("ctl", "approve_merge", now, merge=m))
            elif kind < .975:
                s.call("ctl", "reopen_task", now, task=rng.choice(list(s.tasks)), reason="again")
            elif kind < .985:
                s.call("ctl", "freeze", now)
        except NiisaError:
            pass
        assert not s.api.sandboxes
    want = {k: v for k, v in want.items() if v is not None}
    assert inputs(s.api) == want
    assert len(merged) >= 4 and merged >= {p.id for p in s.proposals.values() if p.state == "accepted"}
    again = Swarm.replay(new_api(), PEOPLE, s.log, lease=20, tries=50)
    again._expire(now)  # a refused call at the end is not in the log, but a lease it found over is
    assert inputs(again.api) == want and again.api.version == s.api.version
    assert {t.id: (t.state, t.version, t.worker, t.tries) for t in again.tasks.values()} == {t.id: (t.state, t.version, t.worker, t.tries) for t in s.tasks.values()}
    assert {p.id: p.state for p in again.proposals.values()} == {p.id: p.state for p in s.proposals.values()}
