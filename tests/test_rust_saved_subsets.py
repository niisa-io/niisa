# SPDX-License-Identifier: AGPL-3.0-only
"""save_subset (stage plan 8a.1) on the Rust server against the reference: the same responses for
saving, replacing and deleting subsets in sandboxes, reading them, committing, refreshing,
reverting and every refusal."""

from __future__ import annotations

import json
import random

import pytest

from conftest import RULES_1
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

DEFS = [
    {"picklist": {"elements": ["NZ01"], "mode": "only"}},
    {"hierarchy": {"below": "Group", "leaves": True}, "sort": {"by": "name", "descending": True}},
    {"text": {"regex": "^AU"}, "description": "Australian entities"},
    {"picklist": {"elements": ["AU01", "NZ01"], "mode": "only"}, "scope": "private", "owner": "ana"},
    {"hierarchy": {"above": "AU01"}},
]
BAD = [{"hierarchy": {"below": "Nowhere"}}, {"picklist": {"elements": ["AU01"], "mode": "some"}}, {"scope": "team"}, "x", {"colour": 1},
       {"elements": ["AU01", "NZ01"]}, {"members": ["AU01"], "sort": {"by": "name"}}]
NAMES = ["Kiwis", "kiwis ", "Aussies", "Mine", "#_Mine", "", "Group Leaves"]
F = {"Measure": "Local Amt", "Scenario": "Actual", "Time": "Jan", "Department": "Ops", "Currency": "AUD"}


def model_dir(tmp_path):
    d = hand_built_model_dir(tmp_path / "m")
    doc = {"format": 1, **json.loads((d / "model.json").read_text())}
    rules = json.loads(json.dumps(RULES_1))
    rules[1]["rule"] = rules[1]["rule"].replace("Account:FX Translated", "Account:{FX Accounts}")
    next(c for c in doc["cubes"] if c["name"] == "Finance")["rules"] = rules
    account = next(x for x in doc["dimensions"] if x["name"] == "Account")
    account.setdefault("subsets", {})["FX Accounts"] = {"hierarchy": {"below": "FX Translated", "leaves": True}}
    entity = next(x for x in doc["dimensions"] if x["name"] == "Entity")
    entity["subsets"] = {"Model Kiwis": {"picklist": {"elements": ["NZ01"], "mode": "only"}}}
    (d / "model.json").write_text(json.dumps(doc))
    return d


def read(subset, sandbox=None):
    args = {"cube": "Finance", "rows": {"dimension": "Entity", "subset": subset}, "filter": F, "include_empty": True}
    return ("read_slice", {**args, **({"sandbox": sandbox} if sandbox else {})})


def scripted():
    c = [("create_sandbox", {}), ("create_sandbox", {})]  # sb1, sb2
    c += [("save_subset", {"sandbox": "sb1", "dimension": "Entity", "name": "Kiwis", "definition": DEFS[0], "op_id": "k"}),
          ("save_subset", {"sandbox": "sb1", "dimension": "Entity", "name": "Kiwis", "definition": DEFS[1], "op_id": "k"}),
          ("save_subset", {"sandbox": "sb1", "dimension": "entity", "name": "model kiwis", "definition": DEFS[2]}),
          ("save_subset", {"sandbox": "sb1", "dimension": "Entity", "name": "Mine", "definition": DEFS[3]}),
          read("Kiwis", "sb1"), read("Kiwis"), read("Model Kiwis", "sb1"), read("Mine", "sb1"),
          ("describe_model", {"sandbox": "sb1"}), ("describe_model", {}), ("diff_sandbox", {"sandbox": "sb1"}),
          ("save_subset", {"sandbox": "sb2", "dimension": "Entity", "name": "Kiwis", "definition": DEFS[4]}),
          ("validate_sandbox", {"sandbox": "sb1"}), ("commit_sandbox", {"sandbox": "sb1"}),
          read("Kiwis"), ("search_elements", {"query": "kiw"}), ("diff_sandbox", {"sandbox": "sb2"}),
          ("refresh_sandbox", {"sandbox": "sb2"}), ("diff_sandbox", {"sandbox": "sb2"}), ("commit_sandbox", {"sandbox": "sb2"}),
          ("create_sandbox", {"revert_version": 1}), ("diff_sandbox", {"sandbox": "sb3"}), ("create_sandbox", {"revert_version": 2}),
          ("commit_sandbox", {"sandbox": "sb4"}), ("describe_model", {}), read("Kiwis"),
          ("create_sandbox", {}), ("save_subset", {"sandbox": "sb5", "dimension": "Entity", "name": "Mine", "delete": True}),
          ("create_sandbox", {"from_sandbox": "sb5"}), ("describe_model", {"sandbox": "sb6"}), ("discard_sandbox", {"sandbox": "sb5"}),
          ("validate_sandbox", {"sandbox": "sb6"})]
    # Refusals
    c += [("save_subset", {"dimension": "Entity", "name": "Kiwis", "definition": DEFS[0]}),
          ("save_subset", {"sandbox": "sb99", "dimension": "Entity", "name": "Kiwis", "definition": DEFS[0]}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Entty", "name": "Kiwis", "definition": DEFS[0]}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Account", "name": "FX Accounts", "definition": DEFS[0]}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Account", "name": "fx accounts", "delete": True}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Entity", "name": "Nope", "delete": True}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Entity", "name": "Kiwis", "definition": DEFS[0], "delete": True}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Entity", "name": "Kiwis"}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Entity"}),
          ("save_subset", {"sandbox": "sb6", "dimension": "Entity", "name": "Kiwis", "definition": DEFS[0], "colour": 1}),
          ("describe_model", {"sandbox": "sb99"})]
    c += [("save_subset", {"sandbox": "sb6", "dimension": "Entity", "name": n, "definition": b}) for n in NAMES for b in BAD[:2]]
    c += [("save_subset", {"sandbox": "sb6", "dimension": "Entity", "name": "Bad", "definition": b}) for b in BAD]
    return c


def random_calls(rng, n):
    calls, open_sb, next_id, version = [], [], 1, 0
    for _ in range(n):
        r = rng.random()
        if not open_sb or r < 0.08:
            calls.append(("create_sandbox", rng.choice([{}, {"revert_version": rng.randint(1, max(1, version))}] if version else [{}])))
            open_sb.append(f"sb{next_id}")
            next_id += 1
        elif r < 0.55:
            args = {"sandbox": rng.choice(open_sb), "dimension": rng.choice(["Entity", "Entity", "Account"]), "name": rng.choice(NAMES[:4])}
            if rng.random() < 0.25:
                args["delete"] = True
            else:
                args["definition"] = rng.choice(DEFS if args["dimension"] == "Entity" else [{"hierarchy": {"below": "EBITDA"}}])
            calls.append(("save_subset", args))
        elif r < 0.7:
            sb = rng.choice(open_sb + [None])
            calls.append(read(rng.choice(NAMES[:4] + ["Model Kiwis"]), sb))
        elif r < 0.78:
            calls.append(("describe_model", rng.choice([{}, {"sandbox": rng.choice(open_sb)}])))
        elif r < 0.84:
            calls.append(("diff_sandbox", {"sandbox": rng.choice(open_sb)}))
        elif r < 0.9:
            calls.append(("refresh_sandbox", {"sandbox": rng.choice(open_sb)}))
        elif r < 0.96:
            sb = rng.choice(open_sb)
            calls.append(("commit_sandbox", {"sandbox": sb}))
            open_sb.remove(sb)  # if it fails (stale), the script reopens nothing: later calls on it are errors, also compared
            version += 1
        else:
            sb = rng.choice(open_sb)
            calls.append(("discard_sandbox", {"sandbox": sb}))
            open_sb.remove(sb)
    return calls


def test_saved_subsets_scripted(binary, tmp_path):
    check_parity(binary, model_dir(tmp_path), scripted(), guard=False)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_saved_subsets_random(binary, tmp_path, seed):
    check_parity(binary, model_dir(tmp_path), random_calls(random.Random(seed), 300))
