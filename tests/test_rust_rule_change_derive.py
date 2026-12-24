# SPDX-License-Identifier: AGPL-3.0-only
"""A rule saved or deleted in a sandbox derives the sandbox's engine from the base's: the rules
the change does not touch keep their cells (Dec 8). The derived engine gets the text cells its
rules read before it works out the changed ones, and is not settled again unless a changed rule
walks a chain along prev()/next(). Before, a rule delete in the sales model fed every text cell
in afterwards as writes (every rule reading text worked out again) and settled from every stored
cell: 11 to 18 s each, now under 1 s.

Checked call by call against a server that always rebuilds (NIISA_REBUILD=1), with the views
checked against a fresh fill (NIISA_CHECK_VIEWS=1)."""

from __future__ import annotations

import os

import test_recursion_smoke as R
import test_rules_4b3a as T
from niisa_ref.export import export_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import RustServer, same

FIN = [{"Entity": e, "Measure": m} for e in T.ALL_ENTITIES for m in T.MEASURES]


def against_rebuild(binary, engine, tmp_path, script):  # noqa: F811
    log = tmp_path / "derive.txt"
    fast = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "0", "NIISA_DERIVE_LOG": "1", "NIISA_CHECK_VIEWS": "1"}, stderr_path=log)
    slow = RustServer(binary, engine, env={**os.environ, "NIISA_REBUILD": "1"})
    try:
        for i, (tool, args) in enumerate(script, start=1):
            message = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": args}}
            try:
                same(slow.handle(message), fast.handle(message))
            except AssertionError as exc:
                raise AssertionError(f"call {i}: {tool} {args}\n{exc}") from None
    finally:
        fast.close()
        slow.close()
    return [x for x in log.read_text().splitlines() if x.startswith("derive:")]


def fin(sb=None):
    return ("read_cells", {"cube": "Fin", "cells": FIN, **({"sandbox": sb} if sb else {})})


def test_rules_that_read_text_cells(binary, tmp_path):  # noqa: F811
    """Rules that pick an element through a text cell (another cube's, and the sandbox's own
    text written before the change), and through attributes: saved, added, deleted."""
    engine = export_dir(T.model_dir(tmp_path / "m", T.doc(T.RULES[:1])))
    script = [
        ("create_sandbox", {"name": "s"}),
        ("save_rule", {"sandbox": "s", "cube": "Fin", "rule": T.RULES[1]}), fin("s"),
        ("write_cells", {"sandbox": "s", "cube": "Set", "cells": [{"cell": {"Entity": "E3", "SetM": "Entity Currency"}, "value": "EUR"},
                                                                  {"cell": {"Entity": "E2", "SetM": "Plan Year"}, "value": "2024"}]}),
        ("save_rule", {"sandbox": "s", "cube": "Fin", "rule": T.RULES[2]}), fin("s"),
        ("save_rule", {"sandbox": "s", "cube": "Fin", "rule": T.RULES[4]}), fin("s"),
        ("save_rule", {"sandbox": "s", "cube": "Fin", "name": "eur", "delete": True}), fin("s"),
        ("write_cells", {"sandbox": "s", "cube": "Set", "cells": [{"cell": {"Entity": "E1", "SetM": "Entity Currency"}, "value": "GBP"}]}),
        fin("s"), ("commit_sandbox", {"sandbox": "s"}), fin(),
        ("create_sandbox", {"name": "t"}),
        ("save_rule", {"sandbox": "t", "cube": "Fin", "rule": T.RULES[0]}),
        ("save_rule", {"sandbox": "t", "cube": "Fin", "rule": T.RULES[3]}), fin("t"),
        ("save_rule", {"sandbox": "t", "cube": "Fin", "name": "rate", "delete": True}), fin("t"),
        ("commit_sandbox", {"sandbox": "t"}), fin(),
    ]
    lines = against_rebuild(binary, engine, tmp_path, script)
    assert sum("rules dirty" in x for x in lines) >= 6, lines  # the derived path, not the rebuild


def test_a_rule_that_walks_a_chain_is_settled(binary, tmp_path):  # noqa: F811
    """A changed rule reading along prev(): its chain is settled (every month in turn), as a
    rebuild does."""
    def chain_doc():  # no stet: a change beside a rule that stets rebuilds (structure.rs derive_side)
        doc = R.roll_forward_doc()
        doc["cubes"][0]["rules"] = ["rule opening for leaves: [Opening] = [Closing, Time:prev(Time)]",
                                    "rule closing for leaves: [Closing] = [Opening] + [Movement]"]
        return doc

    engine = export_dir(R.model_dir(tmp_path, chain_doc))
    cells = [{"Entity": e, "Time": t, "Account": a} for e in ("E0", "E2", "All Entities") for t in ("M00", "M01", "M06", "M12", "Year")
             for a in ("Opening", "Movement", "Closing")]
    read = lambda sb=None: ("read_cells", {"cube": "Bal", "cells": cells, **({"sandbox": sb} if sb else {})})  # noqa: E731
    later = "rule opening for leaves: [Opening] = [Closing, Time:prev(Time)] * 2"
    script = [
        ("create_sandbox", {"name": "s"}),
        ("write_cells", {"sandbox": "s", "cube": "Bal", "cells": [{"cell": {"Entity": e, "Time": t, "Account": "Movement"}, "value": "5"}
                                                                  for e in R.ENTITIES for t in R.MONTHS]}),
        ("commit_sandbox", {"sandbox": "s"}), read(),
        ("create_sandbox", {"name": "t"}),
        ("save_rule", {"sandbox": "t", "cube": "Bal", "rule": "rule closing for leaves: [Closing] = [Opening] + [Movement] * 3"}), read("t"),
        ("save_rule", {"sandbox": "t", "cube": "Bal", "rule": later}), read("t"),
        ("commit_sandbox", {"sandbox": "t"}), read(),
    ]
    lines = against_rebuild(binary, engine, tmp_path, script)
    assert sum("rules dirty" in x for x in lines) >= 2, lines  # the derived path, not the rebuild
