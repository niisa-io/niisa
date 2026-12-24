# SPDX-License-Identifier: AGPL-3.0-only
"""apply_model_document (stage plan 8a.4b) on the Rust server against the reference: the same
operations, notes and refusals for whole documents, scripted and then random. Documents are
made from the reference's own describe_model document as each call runs, so both servers get
the document an agent would send."""

from __future__ import annotations

import copy
import random

import pytest

from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_rules_8a3 import F, grid, model_dir, read
from test_rust_server import check_parity
from test_rust_structure_8a4 import write

DOUBLE = "rule double for leaves: [Reporting Amt, Account:Services] = [Local Amt] * 2"


class Script:
    """Calls made in step with the reference, so a document can be taken from its state."""

    def __init__(self, model_dir_):
        from niisa_ref import load_model_dir, mcp_server
        from niisa_ref.api import Api
        m, data = load_model_dir(model_dir_)
        self.ref = mcp_server.Server(Api(m, data))
        self.calls: list = []
        self.results: list = []

    def __call__(self, *calls):
        for call in calls:
            self.calls.append(call)
            self.results.append(self.ref._run({"name": call[0], "arguments": call[1]}))

    def doc(self, sb=None):
        return copy.deepcopy(self.ref.api.describe_model(sb, document=True)["document"])

    def apply(self, sb, doc, **kw):
        self(("apply_model_document", {"sandbox": sb, "document": doc, **kw}))


def dim(doc, name):
    return next(d for d in doc["dimensions"] if d["name"] == name)


def cube(doc, name):
    return next(c for c in doc["cubes"] if c["name"] == name)


def elements(d):
    if not isinstance(d.get("elements"), dict):
        d["elements"] = {e: {} for e in d.get("elements") or []}
    return d["elements"]


def changed(doc):
    d = copy.deepcopy(doc)
    acc = dim(d, "Account")
    pl = acc["hierarchies"]["P&L"]
    i = pl.index("      Services")
    pl[i + 1:i + 1] = ["      Consulting", "      Training", "        Courses", "        -Refunds", "        *0.5 Half"]
    pl.append("    Rent")
    acc["hierarchies"]["Cash"] = ["Cash View", "  Sales", "  ~Materials", "  Bank Fees"]
    elements(acc)["Seats"] = {"type": "fixed(0)", "unit": "seats"}
    elements(acc)["Sales"] = {**elements(acc).get("Sales", {}), "description": "Product sales"}
    elements(acc)["Headcount"] = {**elements(acc).get("Headcount", {}), "aliases": ["FTE", "Heads"]}
    acc["attributes"] = {**(acc.get("attributes") or {}), "Code": {"kind": "text"}}
    acc.setdefault("subsets", {})["Rev"] = {"hierarchy": {"below": "Revenue", "leaves": True}}
    d["description"] = "Changed"
    d["settings"] = {"max_new_spread_cells": 50}
    d["dimensions"].insert(1, {"name": "Product", "hierarchies": {"Products": ["All Products", "  Widgets"]}})
    cube(d, "Finance")["rules"].insert(0, DOUBLE)
    cube(d, "Finance")["description"] = "The ledger"
    d["cubes"].append({"name": "Sales", "dimensions": ["Product", "Time"]})
    return d


def scripted(model_dir_):
    s = Script(model_dir_)
    s(("create_sandbox", {}), ("create_sandbox", {}))  # sb1, sb2
    base = s.doc()
    s.apply("sb1", base)  # the same: nothing changes
    s.apply("sb1", changed(base), op_id="d1")
    s.apply("sb1", changed(base), op_id="d1")  # replayed
    s.apply("sb1", s.doc("sb1"))
    s(("describe_model", {"sandbox": "sb1"}), ("describe_model", {"sandbox": "sb1", "document": True}),
      ("search_elements", {"query": "courses", "sandbox": "sb1"}),
      write("sb1", "Consulting", "250"), write("sb1", "Half", "10"), read("sb1", "Revenue", "Local Amt"), read("sb1", "Services"),
      ("diff_sandbox", {"sandbox": "sb1"}), ("undo_structure", {"sandbox": "sb1", "steps": 2}), ("describe_model", {"sandbox": "sb1", "document": True}))
    s.apply("sb1", changed(base))  # the two taken back, again
    s(("commit_sandbox", {"sandbox": "sb1"}), read(None, "Revenue", "Local Amt"), grid(), ("describe_model", {}),
      ("describe_model", {"document": True}))
    # sb2 branched before the commit: its document is the new base's; add beside it, then refresh.
    d = s.doc("sb2")
    dim(d, "Account")["hierarchies"]["P&L"].append("    Travel")
    s.apply("sb2", d)
    s(write("sb2", "Travel", "7"), ("refresh_sandbox", {"sandbox": "sb2"}), read("sb2", "Opex", "Local Amt"), ("commit_sandbox", {"sandbox": "sb2"}),
      read(None, "Opex", "Local Amt"))
    # Rules reordered, replaced and deleted; subsets saved and deleted.
    s(("create_sandbox", {}),  # sb3
      ("save_subset", {"sandbox": "sb3", "dimension": "Account", "name": "Old", "definition": {"picklist": {"elements": ["Sales"]}}}))
    d = s.doc("sb3")
    rules = cube(d, "Finance")["rules"]
    rules.reverse()
    rules[0] = rules[0].replace("* 2", "* 3") if isinstance(rules[0], str) else rules[0]
    del rules[1]
    subsets = dim(d, "Account")["subsets"]
    del subsets["Old"]
    subsets["New"] = {"picklist": {"elements": ["Services"]}}
    subsets["FX Accounts"] = {"hierarchy": {"below": "FX Translated", "leaves": True}, "sort": {"by": "name"}}
    s.apply("sb3", d)
    s(read("sb3", "Services"), read("sb3", "Salaries"), ("diff_sandbox", {"sandbox": "sb3"}), ("commit_sandbox", {"sandbox": "sb3"}), read(None, "Services"))
    # Refusals: nothing changes in the sandbox.
    s(("create_sandbox", {}), ("add_elements", {"sandbox": "sb4", "dimension": "Account", "elements": ["Bonus"], "under": "Opex"}))
    base, own = s.doc(), s.doc("sb4")
    refusals = []
    d = copy.deepcopy(own)
    dim(d, "Account")["hierarchies"]["P&L"].remove("      Services")
    refusals.append(d)
    d = copy.deepcopy(own)
    pl = dim(d, "Account")["hierarchies"]["P&L"]
    pl.insert(pl.index("    Revenue") + 1, "      Zeta")
    refusals.append(d)
    d = copy.deepcopy(own)
    elements(dim(d, "Account"))["Headcount"]["aliases"] = ["Heads"]
    refusals.append(d)
    d = copy.deepcopy(own)
    dim(d, "Account")["default"] = "Sales"
    refusals.append(d)
    d = copy.deepcopy(own)
    cube(d, "Finance")["rules"].insert(0, "rule clash for leaves: [Local Amt, Account:Sales] = 1")
    refusals.append(d)
    d = copy.deepcopy(own)
    cube(d, "Finance")["rules"].insert(0, "rule broken for leaves: [Local Amt = 1")
    refusals.append(d)
    d = copy.deepcopy(own)
    d["dimensions"] = [x for x in d["dimensions"] if x["name"] != "Product"]
    refusals.append(d)
    d = copy.deepcopy(own)
    d["cubes"] = [x for x in d["cubes"] if x["name"] != "Sales"]
    refusals.append(d)
    d = copy.deepcopy(own)
    d["format"] = 2
    refusals.append(d)
    d = copy.deepcopy(own)
    del d["format"]
    refusals.append(d)
    d = copy.deepcopy(own)
    dim(d, "Account").setdefault("consolidations", {})["Alt"] = ["Sales", "Services"]
    refusals.append(d)
    d = copy.deepcopy(own)
    d["description"] = None  # null: as if left out
    elements(dim(d, "Account"))["Sales"] = {"description": None, "unit": None}
    refusals.append(d)
    refusals.append(base)  # sb4's own Bonus missing: undo_structure takes it back
    for d in refusals:
        s.apply("sb4", d)
    s(("apply_model_document", {"sandbox": "sb4", "document": ["not", "a", "document"]}), ("apply_model_document", {"sandbox": "sb4"}),
      ("apply_model_document", {"document": base}), ("apply_model_document", {"sandbox": "sb99", "document": base}),
      ("apply_model_document", {"sandbox": "sb4", "document": base, "extra": 1}),
      ("diff_sandbox", {"sandbox": "sb4"}), ("describe_model", {"sandbox": "sb4", "document": True}))
    # A sandbox's own additions kept, beside new ones; a dimension listed first.
    d = s.doc("sb4")
    d["dimensions"].insert(0, {"name": "Channel", "elements": ["Web", "Store"], "attributes": {"Kind": {"kind": "text"}}})
    pl = dim(d, "Account")["hierarchies"]["P&L"]
    pl.insert(pl.index("      Services") + 1, "      Licensing")
    elements(dim(d, "Account"))["Licensing"] = {"description": "Software", "aliases": ["Lic"]}
    s.apply("sb4", d)
    s(write("sb4", "Lic", "5"), read("sb4", "Revenue", "Local Amt"), ("commit_sandbox", {"sandbox": "sb4"}), read(None, "Licensing", "Local Amt"),
      ("describe_model", {}))
    return s.calls


def test_apply_document_matches_reference(binary, tmp_path):
    d = model_dir(tmp_path)
    check_parity(binary, d, scripted(d), guard=False)


# ----- random documents, made in step with the reference ----------------------------------------

TOTALS = {"Account": ["Revenue", "COGS", "Opex"], "Department": ["All Departments"], "Time": ["FY"], "Entity": ["Group"]}


def outline_with(lines, total, new, rng):
    """Outline lines with `new` (relative lines) put among `total`'s children, at a random place."""
    at = next((i for i, x in enumerate(lines) if x.strip().lstrip("-~") == total), None)
    if at is None:
        return False
    depth = (len(lines[at]) - len(lines[at].lstrip(" "))) // 2
    kids = [j for j in range(at + 1, len(lines)) if (len(lines[j]) - len(lines[j].lstrip(" "))) // 2 == depth + 1]
    end = at + 1
    while end < len(lines) and (len(lines[end]) - len(lines[end].lstrip(" "))) // 2 > depth:
        end += 1
    if not kids:
        return False
    place = rng.choice(kids + [end, end])  # mostly at the end; sometimes before a child (refused if before the first)
    lines[place:place] = ["  " * (depth + 1) + x for x in new]
    return True


def mutate(doc, rng, fresh):
    d = copy.deepcopy(doc)
    for _ in range(rng.randint(1, 4)):
        r = rng.random()
        if r < 0.35:
            name = rng.choice(list(TOTALS))
            dd = dim(d, name)
            new = [fresh()] + (["  " + fresh()] if rng.random() < 0.3 else []) + ([rng.choice(["-", "~", "*0.5 "]) + fresh()] if rng.random() < 0.3 else [])
            for lines in (dd.get("hierarchies") or {}).values():
                if outline_with(lines, rng.choice(TOTALS[name]), new, rng):
                    break
            if rng.random() < 0.3:
                elements(dd)[new[0]] = {"description": f"About {new[0]}"}
        elif r < 0.45:
            dd = dim(d, rng.choice(list(TOTALS)))
            if isinstance(dd.get("hierarchies"), dict):
                dd["hierarchies"][fresh()] = [fresh(), "  " + fresh()]
        elif r < 0.5:
            elements(dim(d, rng.choice(list(TOTALS))))[fresh()] = {}
        elif r < 0.6:
            dd = dim(d, rng.choice(list(TOTALS)))
            els = elements(dd)
            names = [x.strip().lstrip("-~") for lines in (dd.get("hierarchies") or {}).values() for x in lines]
            if names:
                e = rng.choice(names)
                meta = els.setdefault(e, {})
                meta[rng.choice(["description", "unit"])] = rng.choice(["", fresh(), None])
                if meta.get(rng.choice(["description", "unit"])) is None:
                    meta.pop("unit", None)
        elif r < 0.67:
            rules = cube(d, "Finance").get("rules") or []
            rng.shuffle(rules)
            if rules and rng.random() < 0.3:
                rules.pop(rng.randrange(len(rules)))
        elif r < 0.74:
            dd = dim(d, "Account")
            subsets = dd.setdefault("subsets", {})
            if subsets and rng.random() < 0.4:
                subsets.pop(rng.choice(list(subsets)))
            else:
                subsets[fresh()] = {"picklist": {"elements": [rng.choice(["Sales", "Services", "Salaries"])]}}
        elif r < 0.8:
            dim(d, rng.choice(list(TOTALS))).setdefault("attributes", {})[fresh()] = {"kind": rng.choice(["text", "alias"])}
        elif r < 0.85:
            d["dimensions"].append({"name": fresh(), "elements": [fresh(), fresh()]})
        elif r < 0.9:
            d["description"] = rng.choice(["A model", fresh(), None])
        elif r < 0.95:
            dd = dim(d, "Account")
            hs = dd.get("hierarchies") or {}
            lines = hs.get(rng.choice(list(hs))) if hs else None
            if lines and len(lines) > 2:
                lines.pop(rng.randrange(1, len(lines)))  # a removal or regrouping: refused
        else:
            d["settings"] = {"max_new_spread_cells": rng.choice([10, 1000])}
    return d


def random_calls(model_dir_, rng, n):
    s = Script(model_dir_)
    counter = [0]

    def fresh():
        counter[0] += 1
        return f"R{counter[0]}"

    for _ in range(n):
        open_ = list(s.ref.api.sandboxes)
        r = rng.random()
        if r < 0.08 or not open_:
            s(("create_sandbox", {}))
            continue
        sb = rng.choice(open_)
        if r < 0.5:
            s.apply(sb, mutate(s.doc(sb), rng, fresh))
        elif r < 0.58:
            s.apply(sb, s.doc(sb))
        elif r < 0.68:
            leaves = [e.name for e in s.ref.api._model(sb).dimensions["Account"].elements if e.is_leaf and e.name.startswith("R")]
            s(write(sb, rng.choice(leaves or ["Sales"]), rng.choice(["", "5", "12.5"])))
        elif r < 0.73 and s.ref.api.sandboxes[sb].structure:
            s(("undo_structure", {"sandbox": sb, "steps": rng.randint(1, len(s.ref.api.sandboxes[sb].structure))}))
        elif r < 0.78:
            s(("refresh_sandbox", {"sandbox": sb}))
        elif r < 0.88:
            s(("commit_sandbox", {"sandbox": sb}), read(None, "Revenue", "Local Amt", Department="All Departments"), grid())
        elif r < 0.92:
            s(("diff_sandbox", {"sandbox": sb}))
        elif r < 0.95:
            s(("discard_sandbox", {"sandbox": sb}))
        else:
            s(("describe_model", {"sandbox": sb, "document": rng.random() < 0.5}))
    return s


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_documents_match_reference(binary, tmp_path, seed):
    d = model_dir(tmp_path)
    s = random_calls(d, random.Random(seed), 160)
    outcomes = [r for c, r in zip(s.calls, s.results) if c[0] == "apply_model_document"]
    applied = sum(1 for r in outcomes if not r["isError"] and '"changes": []' not in r["content"][0]["text"])
    refused = sum(1 for r in outcomes if r["isError"])
    assert applied >= 15 and refused >= 5, (applied, refused)  # the parity run below means something
    check_parity(binary, d, s.calls, guard=False)
