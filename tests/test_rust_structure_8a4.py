# SPDX-License-Identifier: AGPL-3.0-only
"""Additions (stage plan 8a.4) on the Rust server against the reference: the same responses for
elements, hierarchies, attributes, dimensions and cubes added in sandboxes, written to, read,
committed, refreshed (with ids moving by name), undone and reverted, and every refusal;
scripted, then random. Then restarts, `niisa model` and recompiling keep what was added."""

from __future__ import annotations

import json
import random
import signal
import subprocess

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import F, body, cells, durable, grid, model_dir, read, run
from test_rust_server import check_parity


def write(sb, account, value, measure="Local Amt", **at):
    return ("write_cells", {"cube": "Finance", "cells": [{"cell": cells(account, measure, **at)[0], "value": value}], **({"sandbox": sb} if sb else {})})


def add(sb, elements, dimension="Account", **kw):
    return ("add_elements", {"sandbox": sb, "dimension": dimension, "elements": elements, **kw})


DRIVER = {"name": "Driver", "elements": {"Uplift": {"type": "fixed(2)"}, "Note": {"type": "text"}}, "description": "Planning drivers"}
DRIVERS = {"name": "Drivers", "dimensions": ["Entity", "Time", "Driver"], "type_dimensions": ["Driver"], "description": "Inputs for rules"}
UPLIFT = "rule uplift for leaves: [Reporting Amt, Account:Salaries] = [Local Amt] * Drivers![Driver:Uplift]"


def drivers(sb, item, value, entity="AU01"):
    return ("write_cells", {"cube": "Drivers", "cells": [{"cell": {"Entity": entity, "Time": "Jan", "Driver": item}, "value": value}],
                            **({"sandbox": sb} if sb else {})})


def scripted():
    c = [("create_sandbox", {}), ("create_sandbox", {}), ("create_sandbox", {})]  # sb1, sb2, sb3
    c += [add("sb1", ["Consulting", "Training", "  Courses", "  -Refunds"], under="Revenue", after="Sales", op_id="a1"),
          add("sb1", ["Consulting", "Training", "  Courses", "  -Refunds"], under="Revenue", after="Sales", op_id="a1"),
          ("describe_model", {"sandbox": "sb1"}), ("search_elements", {"query": "cours", "sandbox": "sb1"}), ("search_elements", {"query": "cours"}),
          write("sb1", "Consulting", "250"), write("sb1", "Courses", "80"), write("sb1", "Refunds", "30"),
          read("sb1", "Revenue", "Local Amt"), read(None, "Revenue", "Local Amt"), read(None, "Consulting", "Local Amt"), grid("sb1"),
          ("explain_cell", {"cube": "Finance", "cell": cells("Revenue", "Local Amt")[0], "sandbox": "sb1"}),
          ("drill_through", {"cube": "Finance", "cell": cells("Revenue", "Local Amt")[0], "sandbox": "sb1"}),
          add("sb1", ["Consulting"], under="FX Translated"), read("sb1", "Consulting"),
          write("sb1", "Consulting", "40", Entity="NZ01", Currency="NZD"), read("sb1", "Consulting", Entity="NZ01", Currency="NZD"),
          ("explain_cell", {"cube": "Finance", "cell": cells("Consulting")[0], "sandbox": "sb1"}),
          # A subset naming elements after the insertion point resolves to the engine's ids.
          ("save_subset", {"sandbox": "sb1", "dimension": "Account", "name": "Late",
                           "definition": {"picklist": {"elements": ["Allocated Overhead", "Consulting", "Headcount"], "mode": "only"}}}),
          ("read_slice", {"cube": "Finance", "sandbox": "sb1", "rows": {"dimension": "Account", "subset": "Late"}, "include_empty": True,
                          "filter": {**F, "Measure": "Local Amt"}})]
    # A new dimension and cube read by a rule, attributes, a text driver.
    c += [("add_dimension", {"sandbox": "sb2", "dimension": DRIVER}), ("add_cube", {"sandbox": "sb2", "cube": DRIVERS}),
          drivers("sb2", "Uplift", "1.10"), drivers("sb2", "Note", "Board approved"), drivers("sb2", "Uplift", "1.5", "NZ01"),
          ("save_rule", {"sandbox": "sb2", "cube": "Finance", "rule": UPLIFT, "before": "fx_reporting"}),
          read("sb2", "Salaries"), read("sb2", "Salaries", Department="Sales Dept"),
          ("read_cells", {"cube": "Drivers", "sandbox": "sb2", "cells": [{"Entity": "AU01", "Time": "Jan", "Driver": d} for d in ("Uplift", "Note")]}),
          ("read_cells", {"cube": "Drivers", "cells": [{"Entity": "AU01", "Time": "Jan", "Driver": "Uplift"}]}),
          ("describe_model", {"sandbox": "sb2", "document": True}), ("describe_model", {"document": True}),
          ("add_attribute", {"sandbox": "sb2", "dimension": "Entity", "name": "Region", "kind": "text"}),
          ("add_attribute", {"sandbox": "sb2", "dimension": "Entity", "name": "Code", "kind": "alias"}),
          ("add_attribute", {"sandbox": "sb2", "dimension": "Entity", "name": "Size", "kind": "numeric", "type": "fixed(0)"}),
          ("write_cells", {"sandbox": "sb2", "cube": "#_Entity", "cells": [
              {"cell": {"Entity": "AU01", "#_Entity_": "Region"}, "value": "APAC"}, {"cell": {"Entity": "NZ01", "#_Entity_": "Region"}, "value": "APAC"},
              {"cell": {"Entity": "AU01", "#_Entity_": "Code"}, "value": "E01"}, {"cell": {"Entity": "AU01", "#_Entity_": "Size"}, "value": "40"}]}),
          ("read_slice", {"cube": "Finance", "sandbox": "sb2", "rows": {"dimension": "Entity", "parent": "Group", "where": {"Region": "APAC"}},
                          "filter": {"Account": "Sales", "Measure": "Local Amt", "Currency": "All Currencies", "Department": "Sales Dept"}}),
          ("save_subset", {"sandbox": "sb2", "dimension": "Driver", "name": "Numbers", "definition": {"picklist": {"elements": ["Uplift"], "mode": "only"}}}),
          ("describe_model", {"sandbox": "sb2"}), ("search_elements", {"query": "numbers", "sandbox": "sb2"}), ("search_elements", {"query": "numbers"})]
    # sb3 adds under Opex: Bonus takes the id sb1's Consulting gets in the base, so a refresh moves it.
    c += [add("sb3", ["Bonus"], under="Opex"), write("sb3", "Bonus", "40"), write("sb3", "Sales", "999", Time="Feb", Department="Sales Dept"),
          ("diff_sandbox", {"sandbox": "sb1", "cube": "Finance", "cells": cells("Revenue", "Local Amt") + cells("Courses", "Local Amt")}),
          ("diff_sandbox", {"sandbox": "sb3", "against": "sb1"}), ("diff_sandbox", {"sandbox": "sb1", "against": "sb3", "cube": "Finance",
                                                                                     "cells": cells("Consulting", "Local Amt")}),
          ("validate_sandbox", {"sandbox": "sb1"}), ("commit_sandbox", {"sandbox": "sb1"}),
          read(None, "Revenue", "Local Amt"), read(None, "Consulting"), grid(), ("describe_model", {}),
          ("diff_sandbox", {"sandbox": "sb3"}), ("commit_sandbox", {"sandbox": "sb3"}), ("refresh_sandbox", {"sandbox": "sb3"}),
          read("sb3", "Bonus", "Local Amt"), read("sb3", "Consulting", "Local Amt"), ("diff_sandbox", {"sandbox": "sb3"}),
          ("commit_sandbox", {"sandbox": "sb3"}), read(None, "Opex", "Local Amt"), read(None, "Bonus", "Local Amt"),
          read("sb2", "Revenue", "Local Amt"), ("refresh_sandbox", {"sandbox": "sb2"}), read("sb2", "Revenue", "Local Amt"),
          ("commit_sandbox", {"sandbox": "sb2"}), read(None, "Salaries"), drivers(None, "Uplift", "2"), read(None, "Salaries"),
          ("read_cells", {"cube": "Finance", "cells": [{**cells("Sales", "Local Amt", Department="Sales Dept")[0], "Entity": "E01"}]}),
          ("explain_cell", {"cube": "Finance", "cell": cells("Salaries")[0]}), ("describe_model", {})]
    # Undo: ids move by name, writes to what is taken back are dropped.
    c += [("create_sandbox", {}),  # sb5
          add("sb5", ["Travel"], under="Opex"), write("sb5", "Travel", "11"), add("sb5", ["Licensing"], under="Revenue"), write("sb5", "Licensing", "22"),
          read("sb5", "Travel", "Local Amt"), add("sb5", ["Seats"], metadata={"Seats": {"type": "fixed(0)", "unit": "seats"}}),
          ("undo_structure", {"sandbox": "sb5", "steps": 2}), read("sb5", "Travel", "Local Amt"), read("sb5", "Opex", "Local Amt"),
          ("diff_sandbox", {"sandbox": "sb5"}), ("undo_structure", {"sandbox": "sb5"}), ("describe_model", {"sandbox": "sb5"}),
          ("undo_structure", {"sandbox": "sb5"}), ("undo_structure", {"sandbox": "sb5", "steps": 0}), write("sb5", "Sales", "1"),
          ("commit_sandbox", {"sandbox": "sb5"})]
    # Revert keeps additions and empties their cells.
    c += [("create_sandbox", {"revert_version": 1}), ("diff_sandbox", {"sandbox": "sb6"}), ("commit_sandbox", {"sandbox": "sb6"}),
          read(None, "Consulting", "Local Amt"), read(None, "Revenue", "Local Amt"), ("describe_model", {}),
          ("create_sandbox", {"revert_version": 4}), ("commit_sandbox", {"sandbox": "sb7"}),
          ("read_cells", {"cube": "Drivers", "cells": [{"Entity": "AU01", "Time": "Jan", "Driver": d} for d in ("Uplift", "Note")]}), read(None, "Salaries")]
    # Time grows past 4, 8 and 16 elements.
    months = ["Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    c += [("create_sandbox", {}),  # sb8
          add("sb8", months[:2], "Time", under="FY"), write("sb8", "Sales", "10", Time="Apr", Department="Sales Dept"),
          add("sb8", months[2:], "Time", under="FY", after="Apr"),
          add("sb8", ["FY2", "  Q1", "    M1", "    M2", "  Q2", "    M3", "    M4", "    M5", "    M6"], "Time", hierarchy="Next"),
          write("sb8", "Sales", "5", Time="M6", Department="Sales Dept"),
          ("write_cells", {"sandbox": "sb8", "cube": "FX", "cells": [{"cell": {"Currency": "AUD", "Time": "Apr", "FX Measure": "Rate"}, "value": "1"}]}),
          read("sb8", "Sales", "Local Amt", Time="FY", Department="Sales Dept"), read("sb8", "Sales", Time="Apr", Department="Sales Dept"),
          ("commit_sandbox", {"sandbox": "sb8"}), read(None, "Sales", "Local Amt", Time="FY2", Department="Sales Dept"), grid()]
    # The same addition in two sandboxes: the second cannot refresh until it takes it back.
    c += [("create_sandbox", {}), ("create_sandbox", {}),  # sb9, sb10
          add("sb9", ["Dup"], under="Revenue"), write("sb9", "Dup", "1"), add("sb10", ["Dup"], under="Revenue"), write("sb10", "Dup", "2"),
          ("commit_sandbox", {"sandbox": "sb9"}), ("refresh_sandbox", {"sandbox": "sb10"}), ("undo_structure", {"sandbox": "sb10"}),
          ("refresh_sandbox", {"sandbox": "sb10"}), write("sb10", "Dup", "3"), ("commit_sandbox", {"sandbox": "sb10"}), read(None, "Dup", "Local Amt")]
    # Refusals
    c += [("create_sandbox", {})]  # sb11
    bad = [{"elements": ["Materials"], "under": "Revenue"}, {"elements": ["Sales Detail", "  Materials"], "under": "Revenue"},
           {"elements": ["Sales North"], "under": "Sales"}, {"elements": ["X"], "hierarchy": "p&l"}, {"elements": ["X"], "under": "Revenue", "hierarchy": "New"},
           {"elements": ["X"], "after": "Sales"}, {"elements": ["X"], "under": "Revenue", "after": "Salaries"}, {"elements": ["  X"], "under": "Revenue"},
           {"elements": ["X", "  Y"]}, {"elements": ["-X"]}, {"elements": ["Sales"]}, {"elements": ["fte"]}, {"elements": []}, {"elements": "X"},
           {"elements": ["X", ""]}, {"elements": ["X"], "metadata": {"Y": {}}}, {"elements": ["X"], "metadata": {"X": 5}}, {"elements": ["X"], "under": "Nope"},
           {"elements": ["X", "X"], "under": "Revenue"}, {"elements": ["X"], "metadata": {"X": {"type": "money"}}}, {"elements": ["X"], "under": "Revenue",
           "after": "sales"}, {"elements": ["  X"], "hierarchy": "H"}, {"elements": ["A", "B"], "hierarchy": "H"}]
    c += [add("sb11", **b) if "elements" in b else add("sb11", **b) for b in bad]
    c += [add(None, ["X"], under="Revenue"), add("sb99", ["X"], under="Revenue"), ("add_elements", {"sandbox": "sb11", "dimension": "Acount", "elements": ["X"]}),
          ("add_dimension", {"sandbox": "sb11", "dimension": {"name": "entity", "elements": ["X"]}}),
          ("add_dimension", {"sandbox": "sb11", "dimension": {"elements": ["X"]}}), ("add_dimension", {"sandbox": "sb11", "dimension": "Product"}),
          ("add_dimension", {"sandbox": "sb11", "dimension": {"name": "D", "colour": "red"}}), ("add_dimension", {"sandbox": "sb11"}),
          ("add_cube", {"sandbox": "sb11", "cube": {"name": "Finance", "dimensions": ["Entity"]}}),
          ("add_cube", {"sandbox": "sb11", "cube": {"name": "C", "dimensions": ["Nope"]}}), ("add_cube", {"sandbox": "sb11", "cube": {"name": "  "}}),
          ("add_attribute", {"sandbox": "sb11", "dimension": "Entity", "name": "region", "kind": "text"}),
          ("add_attribute", {"sandbox": "sb11", "dimension": "Entity", "name": "Bad", "kind": "colour"}),
          ("add_attribute", {"sandbox": "sb11", "dimension": "Entity", "name": "Bad"}), ("add_attribute", {"sandbox": "sb11", "dimension": "Entity"}),
          ("add_attribute", {"sandbox": "sb11", "dimension": "Entity", "name": "N", "kind": "numeric", "type": "money"}),
          ("undo_structure", {"sandbox": "sb11"}), add("sb11", ["Y"], under="Revenue"), ("undo_structure", {"sandbox": "sb11", "steps": 2}),
          ("undo_structure", {"sandbox": "sb11", "steps": "1"}), ("undo_structure", {"sandbox": "sb11", "steps": True}),
          ("diff_sandbox", {"sandbox": "sb11"}), ("validate_sandbox", {"sandbox": "sb11"}), ("discard_sandbox", {"sandbox": "sb11"})]
    # Text on an added element follows it when a later addition takes its id (E8 lists before E9).
    note = lambda sb, e, v=None: (("write_cells", {"sandbox": sb, "cube": "Drivers", "cells": [{"cell": {"Entity": e, "Time": "Jan", "Driver": "Note"}, "value": v}]})  # noqa: E731
                                  if v is not None else ("read_cells", {"cube": "Drivers", "sandbox": sb, "cells": [{"Entity": e, "Time": "Jan", "Driver": "Note"}]}))
    c += [("create_sandbox", {}),  # sb12
          add("sb12", ["E9"], "Entity", under="Group"), note("sb12", "E9", "nine"), add("sb12", ["E8"], "Entity", under="Group", after="AU01"),
          note("sb12", "E9"), note("sb12", "E8"), ("undo_structure", {"sandbox": "sb12"}), note("sb12", "E9"),
          ("commit_sandbox", {"sandbox": "sb12"}), note(None, "E9")]
    # A sandbox that only saved a subset (no model of its own) finds it by search.
    c += [("create_sandbox", {}),  # sb13
          ("save_subset", {"sandbox": "sb13", "dimension": "Account", "name": "Picked", "definition": {"picklist": {"elements": ["Sales"], "mode": "only"}}}),
          ("search_elements", {"query": "picked", "sandbox": "sb13"}), ("search_elements", {"query": "picked"})]
    return c


def test_additions_match_reference(binary, tmp_path):
    check_parity(binary, model_dir(tmp_path), scripted(), guard=False)


# ----- random, generated in step with the reference --------------------------------------------

TOTALS = {"Account": ["Revenue", "COGS", "Opex", "Statistics", "FX Translated"], "Department": ["All Departments", "Front Office", "Back Office"],
          "Time": ["FY"], "Entity": ["Group"]}
AT = {"Account": "Sales", "Department": "Sales Dept", "Time": "Jan", "Entity": "AU01"}


def random_calls(model_dir_, rng, n):
    from niisa_ref import load_model_dir, mcp_server
    from niisa_ref.api import Api
    m, data = load_model_dir(model_dir_)
    ref = mcp_server.Server(Api(m, data))
    calls = []
    leaves = {d: [] for d in TOTALS}  # names this run added that are leaves
    counter = [0]
    cubes = []

    def run_(call):
        calls.append(call)
        ref._run({"name": call[0], "arguments": call[1]})

    def fresh():
        counter[0] += 1
        return f"N{counter[0]}"

    for _ in range(n):
        open_ = list(ref.api.sandboxes)
        r = rng.random()
        if r < 0.07 or not open_:
            kind = rng.random()
            args = {"from_sandbox": rng.choice(open_)} if kind < 0.15 and open_ else (
                {"revert_version": rng.randint(1, max(1, ref.api.version))} if kind < 0.3 and ref.api.version else
                {"restore_version": rng.randint(0, ref.api.version - 1)} if kind < 0.4 and ref.api.version else {})  # Dec 5
            run_(("create_sandbox", args))
            continue
        sb = rng.choice(open_)
        if r < 0.3:
            dim = rng.choice(list(TOTALS))
            names = [fresh() for _ in range(rng.randint(1, 3))]
            nested = [rng.random() < 0.4 for _ in names[1:]]
            lines = [names[0]] + [("  " if x else "") + nm for x, nm in zip(nested, names[1:])]
            if dim == "Account" and rng.random() < 0.3:
                lines[0] = "-" + lines[0]
            kw = {"under": rng.choice(TOTALS[dim])} if rng.random() < 0.8 else {"hierarchy": fresh()}
            if "hierarchy" in kw:
                lines = [names[0]] + ["  " + nm for nm in names[1:]] if len(names) > 1 else [names[0], "  " + fresh()]
            run_(add(sb, lines, dim, **kw))
            model = ref.api._model(sb)
            for nm in [ln.strip().lstrip("-") for ln in lines]:
                el = next((e for e in model.dimensions[dim].elements if e.name == nm), None)
                if el is not None and el.is_leaf:
                    leaves[dim].append(nm)
        elif r < 0.34:
            name = f"C{fresh()}"
            run_(("add_cube", {"sandbox": sb, "cube": {"name": name, "dimensions": ["Entity", "Time"]}}))
            if name in ref.api._model(sb).cubes:
                cubes.append(name)
        elif r < 0.36:
            run_(("add_attribute", {"sandbox": sb, "dimension": "Department", "name": f"A{fresh()}", "kind": rng.choice(["text", "alias"])}))
        elif r < 0.5:
            dim = rng.choice(list(TOTALS))
            at = dict(AT)
            if leaves[dim] and rng.random() < 0.8:
                at[dim] = rng.choice(leaves[dim])
            run_(("write_cells", {"sandbox": sb, "cube": "Finance", "cells": [{"cell": {**F, **at, "Measure": "Local Amt"}, "value": rng.choice(["", "5", "120.5"])}]}))
        elif r < 0.54 and cubes:
            run_(("write_cells", {"sandbox": sb, "cube": rng.choice(cubes), "cells": [{"cell": {"Entity": "NZ01", "Time": rng.choice(["Jan", "FY"])},
                                                                                       "value": "7"}], **({"spread": "equal"} if rng.random() < 0.5 else {})}))
        elif r < 0.64:
            dim = rng.choice(list(TOTALS))
            at = dict(AT)
            pick = rng.choice(leaves[dim] + TOTALS[dim])
            at[dim] = pick
            run_(("read_cells", {"cube": "Finance", "cells": [{**F, **at, "Measure": rng.choice(["Local Amt", "Reporting Amt"])}],
                                 **({"sandbox": sb} if rng.random() < 0.7 else {})}))
        elif r < 0.67:
            run_(grid(rng.choice([sb, None])))
        elif r < 0.71 and ref.api.sandboxes[sb].structure:
            run_(("undo_structure", {"sandbox": sb, "steps": rng.randint(1, len(ref.api.sandboxes[sb].structure))}))
        elif r < 0.75:
            run_(("diff_sandbox", {"sandbox": sb, **({"against": rng.choice(open_)} if rng.random() < 0.2 else {})}))
        elif r < 0.8:
            run_(("refresh_sandbox", {"sandbox": sb}))
        elif r < 0.9:
            if ref.api.sandboxes[sb].base_version != ref.api.version and rng.random() < 0.7:
                run_(("refresh_sandbox", {"sandbox": sb}))
            run_(("commit_sandbox", {"sandbox": sb}))
            for name in ("Revenue", "Opex", "EBITDA", "FX Translated"):
                run_(read(None, name, rng.choice(["Local Amt", "Reporting Amt"]), Department="All Departments"))
            run_(grid())
        elif r < 0.93:
            run_(("discard_sandbox", {"sandbox": sb}))
        elif r < 0.96:
            if rng.random() < 0.4:  # restructure_cube order (Dec 5): Finance's dimensions in a random order
                names = [d.name for d in ref.api._cube("Finance", sb).dims]
                rng.shuffle(names)
                run_(("restructure_cube", {"sandbox": sb, "cube": "Finance", "steps": [{"order": names}]}))
                run_(("describe_model", {"sandbox": sb, "cube": "Finance"}))
            else:
                run_(("describe_model", {"sandbox": sb}))
        else:
            dim = rng.choice(list(TOTALS))
            run_(("search_elements", {"query": rng.choice(leaves[dim] or ["Sales"]), "sandbox": sb}))
    return calls


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_random_additions_match_reference(binary, tmp_path, seed):
    d = model_dir(tmp_path)
    check_parity(binary, d, random_calls(d, random.Random(seed), 250), guard=False)


# ----- persistence ------------------------------------------------------------------------------

# Commit 1 adds Bonus under Opex (late in the document); commit 2 adds Consulting under Revenue
# (earlier). Ids follow the commits, so a restart must compile commit by commit, not once.
CHANGES = [("create_sandbox", {}), add("sb1", ["Bonus"], under="Opex"), write("sb1", "Bonus", "40"),
           ("add_dimension", {"sandbox": "sb1", "dimension": DRIVER}), ("add_cube", {"sandbox": "sb1", "cube": DRIVERS}),
           drivers("sb1", "Uplift", "1.10"), drivers("sb1", "Note", "Board approved"),
           ("save_rule", {"sandbox": "sb1", "cube": "Finance", "rule": UPLIFT, "before": "fx_reporting"}),
           ("commit_sandbox", {"sandbox": "sb1"}),
           ("create_sandbox", {}), add("sb2", ["Consulting"], under="Revenue"), write("sb2", "Consulting", "60"),
           ("add_attribute", {"sandbox": "sb2", "dimension": "Entity", "name": "Code", "kind": "alias"}),
           ("write_cells", {"sandbox": "sb2", "cube": "#_Entity", "cells": [{"cell": {"Entity": "AU01", "#_Entity_": "Code"}, "value": "E01"}]}),
           ("save_subset", {"sandbox": "sb2", "dimension": "Driver", "name": "Numbers", "definition": {"picklist": {"elements": ["Uplift"], "mode": "only"}}}),
           ("commit_sandbox", {"sandbox": "sb2"}),
           write(None, "Bonus", "45")]
PROBES = [read(None, "Bonus", "Local Amt"), read(None, "Consulting", "Local Amt"), read(None, "Opex", "Local Amt"), read(None, "Revenue", "Local Amt"),
          read(None, "Salaries"), ("read_cells", {"cube": "Drivers", "cells": [{"Entity": "AU01", "Time": "Jan", "Driver": d} for d in ("Uplift", "Note")]}),
          ("read_cells", {"cube": "Finance", "cells": [{**cells("Sales", "Local Amt", Department="Sales Dept")[0], "Entity": "E01"}]}),
          grid(), ("describe_model", {}), ("explain_cell", {"cube": "Finance", "cell": cells("Consulting", "Local Amt")[0]}),
          ("read_slice", {"cube": "Drivers", "rows": {"dimension": "Driver", "subset": "Numbers"}, "filter": {"Entity": "AU01", "Time": "Jan"}})]


def strip(xs):
    return [{k: v for k, v in x.items() if k not in ("context", "open_sandboxes")} for x in xs]


@pytest.mark.parametrize("stop", ["close", "kill", "checkpoint"])
def test_additions_survive_a_restart(binary, tmp_path, stop):
    from niisa_ref.export import export_dir
    engine = export_dir(model_dir(tmp_path))
    s = durable(binary, engine, tmp_path, "1")
    done = run(s, CHANGES)
    assert [d.get("version") for d in done if "committed" in d] == [1, 2], done
    before = run(s, PROBES)
    assert before[0]["cells"][0]["value"] == "45.00" and before[1]["cells"][0]["value"] == "60.00", before[:2]
    if stop == "kill":
        s.proc.send_signal(signal.SIGKILL)
        s.proc.wait()
    else:
        s.close()
    if stop == "checkpoint":
        subprocess.run([str(binary), "checkpoint", str(engine)], check=True, capture_output=True)
    s = durable(binary, engine, tmp_path, "2")
    after = run(s, PROBES)
    assert strip(after) == strip(before)
    # Writes and additions after the restart go on numbering from the commits.
    sid = run(s, [("create_sandbox", {})], start=49)[0]["sandbox"]
    more = run(s, [add(sid, ["Travel"], under="Opex"), write(sid, "Travel", "5"), ("commit_sandbox", {"sandbox": sid}),
                   read(None, "Opex", "Local Amt"), ("create_sandbox", {"revert_version": 2})], start=50)
    assert more[2].get("version") == 4 and more[3]["cells"][0]["value"] == "150.00", more
    # Dec 5: an undo deletes what the version added, the history read back after the restart
    assert more[4]["structure_deleted"] == [{"dimension": "Account", "element": "Consulting"}, {"dimension": "Entity", "attribute": "Code"}]
    s.close()
    s = durable(binary, engine, tmp_path, "3")
    assert run(s, [read(None, "Opex", "Local Amt")], start=90)[0]["cells"][0]["value"] == "150.00"
    s.close()


def test_a_restart_replays_only_new_structure(binary, tmp_path):
    """Dec 26 (roadmap item 3): a start keeps its structure replay (structure.cache.json) and the
    next start replays only the versions committed after it. Starts from the kept replay, checked
    against a full replay (NIISA_CHECK_STRUCTURE_CACHE=1), from none (NIISA_NO_STRUCTURE_CACHE=1)
    and from a damaged one all give the same model."""
    import os
    from niisa_ref.export import export_dir
    from test_rust_server import RustServer
    engine = export_dir(model_dir(tmp_path))
    cache = engine / "structure.cache.json"

    def start(name, **env):
        return RustServer(binary, engine, durable=True, env={**os.environ, **env}, stderr_path=tmp_path / f"{name}.err")

    s = start("1")
    run(s, CHANGES)
    before = run(s, PROBES)
    s.close()
    assert not cache.exists()  # versions committed while serving: kept at the next start
    s = start("2")
    assert strip(run(s, PROBES)) == strip(before)
    kept = json.loads(cache.read_text())
    assert kept["through"] == 2
    sid = run(s, [("create_sandbox", {})], start=49)[0]["sandbox"]
    run(s, [add(sid, ["Travel"], under="Opex"), write(sid, "Travel", "5"), ("commit_sandbox", {"sandbox": sid})], start=50)
    after = run(s, PROBES + [read(None, "Opex", "Local Amt")], start=60)
    s.close()
    for i, env in enumerate([{"NIISA_CHECK_STRUCTURE_CACHE": "1"}, {}, {"NIISA_NO_STRUCTURE_CACHE": "1"}]):
        s = start(f"3{i}", **env)
        assert strip(run(s, PROBES + [read(None, "Opex", "Local Amt")], start=90)) == strip(after), env
        s.close()
        if i == 0:
            assert json.loads(cache.read_text())["through"] == 4
    cache.write_text(cache.read_text()[:-40] + "x" * 40)  # damaged: not used, written again
    s = start("4")
    assert strip(run(s, PROBES + [read(None, "Opex", "Local Amt")], start=90)) == strip(after)
    s.close()
    assert json.loads(cache.read_text())["through"] == 4


def test_niisa_model_and_compile_keep_additions(binary, tmp_path):
    from niisa_ref.export import export_dir
    engine = export_dir(model_dir(tmp_path))
    s = durable(binary, engine, tmp_path, "1")
    run(s, CHANGES)
    before = run(s, PROBES)
    s.close()
    out = tmp_path / "written"
    subprocess.run([str(binary), "model", str(engine), "--out", str(out)], check=True, capture_output=True)
    doc = json.loads((out / "model.json").read_text())
    assert [d["name"] for d in doc["dimensions"]][-1] == "Driver" and [c["name"] for c in doc["cubes"]][-1] == "Drivers"
    fresh = tmp_path / "fresh"
    subprocess.run([str(binary), "compile", str(out), "--out", str(fresh)], check=True, capture_output=True)
    s = durable(binary, fresh, tmp_path, "2")
    got = run(s, PROBES)
    s.close()
    assert strip(got)[:8] == strip(before)[:8]
    # Compiling back into the engine directory checks against the document with the additions:
    # leaving one out is a removal, refused; the written document keeps the commits.
    dropped = json.loads(json.dumps(doc))
    pl = next(d for d in dropped["dimensions"] if d["name"] == "Account")["hierarchies"]["P&L"]
    pl.remove(next(x for x in pl if x.strip() == "Bonus"))
    (out / "model.json").write_text(json.dumps(dropped))
    refused = subprocess.run([str(binary), "compile", str(out), "--out", str(engine)], capture_output=True, text=True)
    assert refused.returncode != 0 and "Element 'Bonus' of 'Account' was removed." in refused.stdout + refused.stderr
    (out / "model.json").write_text(json.dumps(doc))
    kept = json.loads(subprocess.run([str(binary), "compile", str(out), "--out", str(engine)], check=True, capture_output=True, text=True).stdout)
    assert kept["commits_kept"] == 3
    s = durable(binary, engine, tmp_path, "3")
    assert strip(run(s, PROBES)) == strip(before)
    s.close()


WIDE = [{"name": f"Wide{i}", "elements": [f"W{i}.{j}" for j in range(70000)]} for i in range(4)]  # 17 bits each
BIG = [{"Wide0": "W0.5", "Wide1": "W1.69999", "Wide2": "W2.0", "Wide3": "W3.123"}, {"Wide0": "W0.6", "Wide1": "W1.1", "Wide2": "W2.2", "Wide3": "W3.3"}]


def widening_calls():
    """sb1 adds a cube needing 68 key bits while sb2 holds writes: the server widens its keys."""
    return ([("create_sandbox", {}), ("create_sandbox", {}), write("sb2", "Sales", "77"), read("sb2", "Revenue", "Local Amt")]
            + [("add_dimension", {"sandbox": "sb1", "dimension": d}) for d in WIDE]
            + [("add_cube", {"sandbox": "sb1", "cube": {"name": "Big", "dimensions": [d["name"] for d in WIDE]}}),
               ("write_cells", {"sandbox": "sb1", "cube": "Big", "cells": [{"cell": BIG[0], "value": "12.5"}, {"cell": BIG[1], "value": "3"}]}),
               ("read_cells", {"cube": "Big", "sandbox": "sb1", "cells": BIG}),
               read("sb2", "Revenue", "Local Amt"), write("sb2", "Services", "5"), read("sb2", "Revenue", "Local Amt"),
               ("commit_sandbox", {"sandbox": "sb1"}), ("read_cells", {"cube": "Big", "cells": BIG}),
               ("refresh_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}), read(None, "Revenue", "Local Amt"), grid()])


def test_keys_widen_past_64_bits(binary, tmp_path):
    """A 64-bit server widens its keys to 128 bits for a cube that needs more, and answers as the
    reference (which has no such limit) does; a restart starts with the wide keys."""
    check_parity(binary, model_dir(tmp_path / "parity"), widening_calls(), guard=False)
    from niisa_ref.export import export_dir
    engine = export_dir(model_dir(tmp_path / "durable"))
    s = durable(binary, engine, tmp_path, "1")
    out = run(s, widening_calls())
    assert [c["value"] for c in out[-5]["cells"]] == ["12.50", "3.00"], out[-5]
    s.close()
    s = durable(binary, engine, tmp_path, "2")
    after = run(s, [("read_cells", {"cube": "Big", "cells": BIG}), read(None, "Revenue", "Local Amt")], start=50)
    assert [c["value"] for c in after[0]["cells"]] == ["12.50", "3.00"] and after[1]["cells"][0]["value"] == out[-2]["cells"][0]["value"], after
    s.close()


def test_a_rule_on_a_cube_added_in_the_same_sandbox(binary, tmp_path):
    """Claude Desktop's first build (Nov 19): dimensions and a cube added, then save_rule on that
    cube in the same sandbox. The answer's context named the cube from the base's cubes, which do
    not have it yet (a panic: index out of bounds)."""
    dims = [{"name": "Region", "hierarchies": {"Regions": ["All Regions", "  North", "  South"]}},
            {"name": "Item", "hierarchies": {"Items": ["All Items", "  Bikes", "    Road", "    City", "  Locks"]}},
            {"name": "Month", "hierarchies": {"Year": ["Year", "  Jan", "  Feb", "  Mar"]}},
            {"name": "Measure", "elements": {"Units": {"type": "fixed(0)"}, "Price": {}, "Revenue": {}}}]
    at = {"Region": "North", "Item": "Road", "Month": "Jan"}
    calls = ([("create_sandbox", {})] + [("add_dimension", {"sandbox": "sb1", "dimension": d}) for d in dims]
             + [("add_cube", {"sandbox": "sb1", "cube": {"name": "Sales", "dimensions": ["Region", "Item", "Month", "Measure"],
                                                         "type_dimensions": ["Measure"]}}),
                ("save_rule", {"sandbox": "sb1", "cube": "Sales", "rule": {"description": "Units times price.",
                                                                           "rule": "rule revenue for leaves: [Measure:Revenue] = [Measure:Units] * [Measure:Price]"}}),
                ("write_cells", {"sandbox": "sb1", "cube": "Sales", "cells": [{"cell": {**at, "Measure": "Units"}, "value": "170"},
                                                                              {"cell": {**at, "Measure": "Price"}, "value": "1800"}]}),
                ("write_cells", {"sandbox": "sb1", "cube": "Sales", "spread": "equal",
                                 "cells": [{"cell": {"Region": "South", "Item": "City", "Month": "Year", "Measure": "Units"}, "value": "90"}]}),
                ("read_cells", {"cube": "Sales", "sandbox": "sb1", "cells": [{**at, "Measure": "Revenue"},
                                                                             {"Region": "All Regions", "Item": "All Items", "Month": "Year", "Measure": "Units"}]}),
                ("explain_cell", {"cube": "Sales", "sandbox": "sb1", "cell": {**at, "Measure": "Revenue"}}),
                ("save_rule", {"sandbox": "sb1", "cube": "Sales", "rule": "rule revenue for leaves: [Measure:Revenue] = [Measure:Units] * [Measure:Price] * 2"}),
                ("read_cells", {"cube": "Sales", "sandbox": "sb1", "cells": [{**at, "Measure": "Revenue"}]}),
                ("commit_sandbox", {"sandbox": "sb1"}),
                ("read_slice", {"cube": "Sales", "rows": {"dimension": "Item", "parent": "All Items"}, "columns": {"dimension": "Region", "parent": "All Regions"},
                                "filter": {"Month": "Year", "Measure": "Revenue"}})])
    check_parity(binary, model_dir(tmp_path / "with-cubes"), calls, guard=False)
    empty = tmp_path / "empty"  # as `niisa init` makes it: no cubes in the base at all
    (empty / "data").mkdir(parents=True)
    (empty / "model.json").write_text(json.dumps({"format": 1, "name": "demo", "dimensions": [], "cubes": []}))
    check_parity(binary, empty, calls, guard=False)


def test_a_bug_inside_a_call_is_a_tool_error(tmp_path, monkeypatch):
    """A panic (a bug) is answered as a tool error, not a JSON-RPC error: clients such as Claude
    Desktop restart a server on a protocol error (Nov 19). The Rust server then opens the model
    again from disk, losing its open sandboxes (crash-only writes): tests/test_rust_crash_only.py."""
    monkeypatch.setenv("NIISA_TEST_PANIC", "save_rule")
    from niisa_ref import load_model_dir, mcp_server
    from niisa_ref.api import Api
    from test_rust_server import py_handle
    m, data = load_model_dir(model_dir(tmp_path / "again"))
    out = py_handle(mcp_server.Server(Api(m, data)), {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                      "params": {"name": "save_rule", "arguments": {"cube": "Finance", "rule": UPLIFT}}})
    body_ = json.loads(out["result"]["content"][0]["text"])
    assert out["result"]["isError"] and body_["error"] == "InternalError" and "NIISA_TEST_PANIC" in body_["problem"], out
