# SPDX-License-Identifier: AGPL-3.0-only
"""A balance roll-forward, the recursion planning models are full of: Opening of one month is
Closing of the month before, Closing is Opening plus Movement, from an opening balance at time
zero (M00). Planned at a consolidated level (Movement for All Entities, spread) and read there.

Today it is written as one rule per month for each, since the rule language has no relative
time reference and refuses rules that read each other (test_one_rule_roll_forward_is_refused
records that limit). The reference must match a full recompute; the Rust server must match the
reference."""

from __future__ import annotations

import csv
import json
import random
from decimal import Decimal

import pytest

from niisa_ref import load_model_dir
from niisa_ref.api import Api
from niisa_ref.errors import RuleError
from niisa_ref.model import Model
from test_rules_8a3 import check_oracle
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity

MONTHS = [f"M{i:02}" for i in range(13)]
ENTITIES = ["E0", "E1", "E2", "E3"]


def roll_forward_doc(months=MONTHS, entities=ENTITIES):
    rules = [f"rule close_{m} for leaves: [Closing, Time:{m}] = [Opening, Time:{m}] + [Movement, Time:{m}]" for m in months]
    rules += [f"rule open_{m} for leaves: [Opening, Time:{m}] = [Closing, Time:{p}]" for p, m in zip(months, months[1:])]
    return {"format": 1, "name": "balances",
            "dimensions": [{"name": "Entity", "hierarchies": {"Entities": ["All Entities"] + [f"  {e}" for e in entities]}},
                           {"name": "Time", "hierarchies": {"Year": ["Year"] + [f"  {m}" for m in months]}},
                           {"name": "Account", "elements": ["Opening", "Movement", "Closing"]}],
            "cubes": [{"name": "Bal", "dimensions": ["Entity", "Time", "Account"], "rules": rules}]}


TWO_RULES = ['rule opening for leaves: [Opening] = if(Time = "M00", stet, [Closing, Time:prev(Time)])',
             "rule closing for leaves: [Closing] = [Opening] + [Movement]"]


def two_rule_doc():
    """The roll-forward as two rules (4b.4): Opening is the Closing of the month before (prev),
    typed at time zero (stet)."""
    doc = roll_forward_doc()
    doc["cubes"][0]["rules"] = list(TWO_RULES)
    return doc


DOCS = {"per month": roll_forward_doc, "two rules": two_rule_doc}


def model_dir(tmp_path, doc=roll_forward_doc):
    d = tmp_path / "balances"
    (d / "data").mkdir(parents=True)
    (d / "model.json").write_text(json.dumps(doc()))
    rng = random.Random(3)
    with open(d / "data" / "Bal.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Entity", "Time", "Account", "value"])
        for e in ENTITIES:
            w.writerow([e, "M00", "Opening", f"{rng.randint(1000, 9000)}.00"])
            for m in MONTHS[1:]:
                w.writerow([e, m, "Movement", f"{rng.randint(-500, 800)}.00"])
    return d


def cell(e, t, a):
    return {"Entity": e, "Time": t, "Account": a}


def values(api, cells, sandbox=None):
    return [c["value"] for c in api.read_cells("Bal", cells, sandbox)["cells"]]


@pytest.mark.parametrize("doc", DOCS)
def test_roll_forward_from_time_zero(tmp_path, doc):
    m, data = load_model_dir(model_dir(tmp_path, DOCS[doc]))
    api = Api(m, data)
    for e in ENTITIES:
        opening = Decimal(values(api, [cell(e, "M00", "Opening")])[0])
        movements = [Decimal(v or 0) for v in values(api, [cell(e, t, "Movement") for t in MONTHS[1:]])]
        closings = [Decimal(v) for v in values(api, [cell(e, t, "Closing") for t in MONTHS])]
        running = opening
        for i, t in enumerate(MONTHS):
            running += movements[i - 1] if i else 0
            assert closings[i] == running, (e, t)
        assert values(api, [cell(e, "M05", "Opening")]) == values(api, [cell(e, "M04", "Closing")])
    check_oracle(api)


@pytest.mark.parametrize("doc", DOCS)
def test_plan_at_a_consolidated_level_rolls_forward(tmp_path, doc):
    m, data = load_model_dir(model_dir(tmp_path, DOCS[doc]))
    api = Api(m, data)
    before = [Decimal(v) for v in values(api, [cell("All Entities", t, "Closing") for t in MONTHS])]
    old = Decimal(values(api, [cell("All Entities", "M03", "Movement")])[0])
    sb = api.create_sandbox()["sandbox"]
    api.write_cells(sb, "Bal", [{"cell": cell("All Entities", "M03", "Movement"), "value": "3000"}], spread="proportional")
    after = [Decimal(v) for v in values(api, [cell("All Entities", t, "Closing") for t in MONTHS], sb)]
    shift = Decimal("3000") - old
    assert after[:3] == before[:3]  # months before the change keep their balances
    assert all(a - b == shift for a, b in zip(after[3:], before[3:]))  # every later month moves by the change
    explained = api.explain_cell("Bal", cell("E0", "M12", "Closing"), sb)
    assert explained["rule"] == ("close_M12" if doc == "per month" else "closing")
    check_oracle(api, api.sandboxes[sb].engine, api.sandboxes[sb].model)
    api.commit_sandbox(sb)
    check_oracle(api)


@pytest.mark.parametrize("doc", DOCS)
def test_roll_forward_matches_reference(binary, tmp_path, doc):
    grid = {"cube": "Bal", "rows": {"dimension": "Time", "parent": "Year"}, "columns": {"dimension": "Account", "leaves": True},
            "filter": {"Entity": "All Entities"}, "include_empty": True}
    calls = [("read_cells", {"cube": "Bal", "cells": [cell("All Entities", t, a) for t in ("M00", "M06", "M12") for a in ("Opening", "Closing")]}),
             ("read_slice", grid),  # a flat dimension (Account) on an axis
             ("create_sandbox", {}),
             ("write_cells", {"sandbox": "sb1", "cube": "Bal", "spread": "proportional",
                              "cells": [{"cell": cell("All Entities", "M03", "Movement"), "value": "3000"}]}),
             ("write_cells", {"sandbox": "sb1", "cube": "Bal", "cells": [{"cell": cell("E2", "M00", "Opening"), "value": "0"}]}),
             ("read_slice", {**grid, "sandbox": "sb1"}),
             ("explain_cell", {"cube": "Bal", "cell": cell("All Entities", "M12", "Closing"), "sandbox": "sb1"}),
             ("explain_cell", {"cube": "Bal", "cell": cell("E1", "M07", "Opening"), "sandbox": "sb1"}),
             ("diff_sandbox", {"sandbox": "sb1"}), ("commit_sandbox", {"sandbox": "sb1"}), ("read_slice", grid)]
    if doc == "two rules":
        calls += [("explain_cell", {"cube": "Bal", "cell": cell("E1", "M07", "Opening"), "trace": True}),
                  ("write_cells", {"cube": "Bal", "cells": [{"cell": cell("E3", "M00", "Opening"), "value": "12.50"}]}),
                  ("read_slice", grid)]
    check_parity(binary, model_dir(tmp_path, DOCS[doc]), calls, guard=False)


def test_one_rule_roll_forward_is_refused():
    """Rules reading each other without prev() or next() are a cycle: one closing rule for every
    month reads the opening rules, which read it back unshifted, so the compiler refuses it.
    With prev() the same roll-forward is two rules (two_rule_doc)."""
    doc = roll_forward_doc()
    doc["cubes"][0]["rules"] = ["rule closing for leaves: [Closing] = [Opening] + [Movement]"] + doc["cubes"][0]["rules"][len(MONTHS):]
    with pytest.raises(RuleError, match="form a cycle"):
        Model.from_dict(doc)


@pytest.mark.parametrize("rules,message", [
    (["rule opening for leaves: [Opening] = [Closing, Time:next(Time)]", "rule closing for leaves: [Closing] = [Opening, Time:prev(Time)] + [Movement]"],
     "read each other along more than one dimension or direction"),
    (["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)] + [Closing]", "rule closing for leaves: [Closing] = [Opening] + [Movement]"],
     "form a cycle"),
    # A total along Time holds later months too (Year holds M12), so a cell reads itself (Nov 29:
    # such a rule hung the server in Claude Desktop): by parent() and by name.
    (["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]", "rule closing for leaves: [Closing] = [Opening, Time:parent(Time)] + [Movement]"],
     r"rule 'closing' reads a total of Time from them \(Time:parent\(Time\)\)"),
    (["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]", "rule closing for leaves: [Closing] = [Opening, Time:Year] + [Movement]"],
     r"rule 'closing' reads a total of Time from them \(Time:Year\)"),
])
def test_rules_reading_each_other_both_ways_are_refused(rules, message):
    doc = roll_forward_doc()
    doc["cubes"][0]["rules"] = rules
    with pytest.raises(RuleError, match=message):
        Model.from_dict(doc)


def test_prev_and_next_with_steps(tmp_path):
    """prev(Time, 3) and next(Time): neighbours at the same level; past either end, empty."""
    doc = roll_forward_doc()
    doc["dimensions"][2]["elements"] += ["Back", "Ahead"]
    doc["cubes"][0]["rules"] = ["rule back for leaves: [Back] = [Movement, Time:prev(Time, 3)]",
                                "rule ahead for leaves: [Ahead] = [Movement, Time:next(Time)]"]
    m, data = load_model_dir(model_dir(tmp_path, lambda: doc))
    api = Api(m, data)
    mv = values(api, [cell("E1", t, "Movement") for t in MONTHS])
    assert values(api, [cell("E1", t, "Back") for t in MONTHS]) == [None, None, None] + mv[:-3]
    assert values(api, [cell("E1", t, "Ahead") for t in MONTHS]) == mv[1:] + [None]
    check_oracle(api)


def test_rust_compiles_alike(binary, tmp_path):
    from test_rust_compile import python, rust
    variants = [TWO_RULES,
                ["rule back for leaves: [Opening] = [Movement, Time:prev(Time, 3)] + [Movement, Time:next(Time)]"],
                ["rule self for leaves: [Closing] = [Closing, Time:prev(Time)] + [Movement]"],
                ['rule p for leaves: [Closing] = if(prev(Time) = "M03", [Movement], 0)'],
                # a total read from outside the chain (an input, or another dimension's total) is fine
                ["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]", "rule closing for leaves: [Closing] = [Opening] + [Movement, Time:parent(Time)]"],
                ["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]", "rule closing for leaves: [Closing] = [Opening, Entity:parent(Entity)] + [Movement]"],
                # refused: both ways, unshifted, a bad step count, a mismatched dimension
                ["rule opening for leaves: [Opening] = [Closing, Time:next(Time)]", "rule closing for leaves: [Closing] = [Opening, Time:prev(Time)] + [Movement]"],
                ["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)] + [Closing]", "rule closing for leaves: [Closing] = [Opening] + [Movement]"],
                ["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]", "rule closing for leaves: [Closing] = [Opening, Time:parent(Time)] + [Movement]"],
                ["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]", "rule closing for leaves: [Closing] = [Opening, Time:Year] + [Movement]"],
                ["rule bad for leaves: [Opening] = [Movement, Time:prev(Time, 0)]"],
                ["rule bad for leaves: [Opening] = [Movement, Time:prev(Time, 1.5)]"],
                ["rule bad for leaves: [Opening] = [Movement, Time:prev(Entity)]"]]
    for k, rules in enumerate(variants):
        doc = roll_forward_doc()
        doc["cubes"][0]["rules"] = rules
        (tmp_path / f"v{k}").mkdir()
        assert rust(binary, doc, tmp_path / f"v{k}") == python(doc), rules
