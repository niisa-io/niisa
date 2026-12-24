# SPDX-License-Identifier: AGPL-3.0-only
"""The overwrite warning (Dec 8, from the second agent trial: an agent refused over its partner's
cells refreshed and committed again, silently replacing the partner's plan). A refresh that finds
this sandbox's values replace other commits' changes says which versions made them
(conflicts_by_version) and keeps them; the sandbox then commits only with keep_mine: true. A
refused commit names them too. Both servers alike."""

from __future__ import annotations

import json

from niisa_ref.api import Api, ApiError
from niisa_ref.data import load_model_dir
from test_rust_engine import binary  # noqa: F401 (a fixture)
from test_rust_server import check_parity, hand_built_model_dir

CELL = {"Entity": "AU01", "Account": "Sales", "Department": "Ops", "Scenario": "Actual", "Currency": "AUD", "Measure": "Local Amt", "Time": "Jan"}
OTHER = {**CELL, "Time": "Feb"}


def write(sb, cell, value):
    return ("write_cells", {"sandbox": sb, "cube": "Finance", "cells": [{"cell": cell, "value": value}]})


CALLS = [
    ("create_sandbox", {}), ("create_sandbox", {}),  # sb1 and sb2, two agents on the same cells
    write("sb1", CELL, 100), write("sb1", OTHER, 7),
    ("commit_sandbox", {"sandbox": "sb1"}),
    write("sb2", CELL, 200),
    ("commit_sandbox", {"sandbox": "sb2"}),  # refused: names version 1 (sandbox sb1)
    ("commit_sandbox", {"sandbox": "sb2"}),  # refused again: refreshed, but it would still replace sb1's cell
    ("diff_sandbox", {"sandbox": "sb2", "cube": "Finance", "cells": [CELL]}),
    ("commit_sandbox", {"sandbox": "sb2", "keep_mine": True}),  # replaces it, as asked
    ("read_cells", {"cube": "Finance", "cells": [CELL, OTHER]}),
    # An explicit refresh finds it too.
    ("create_sandbox", {}), ("create_sandbox", {}),  # sb3, sb4
    write("sb3", CELL, 300), ("commit_sandbox", {"sandbox": "sb3"}),
    write("sb4", CELL, 400), write("sb4", {**CELL, "Entity": "NZ01", "Currency": "NZD"}, 5),
    ("refresh_sandbox", {"sandbox": "sb4"}),  # conflicts_by_version, and the note says keep_mine
    ("refresh_sandbox", {"sandbox": "sb4"}),  # current: no conflicts now, but it still replaces sb3's cell
    ("commit_sandbox", {"sandbox": "sb4"}),  # refused
    ("discard_sandbox", {"sandbox": "sb4"}),
    # Different cells: no warning, no keep_mine needed.
    ("create_sandbox", {}), ("create_sandbox", {}),  # sb5, sb6
    write("sb5", CELL, 500), ("commit_sandbox", {"sandbox": "sb5"}),
    write("sb6", OTHER, 600), ("commit_sandbox", {"sandbox": "sb6"}),
    ("create_sandbox", {}), write("sb7", CELL, 700),
    ("commit_sandbox", {"sandbox": "sb7", "keep_mine": True}),  # keep_mine with nothing to replace: commits
    ("read_cells", {"cube": "Finance", "cells": [CELL, OTHER]}),
]


def test_alike(binary, tmp_path):
    check_parity(binary, hand_built_model_dir(tmp_path / "m"), CALLS, guard=False)


def test_what_agents_are_told(tmp_path):
    api = Api(*load_model_dir(hand_built_model_dir(tmp_path / "m")))
    one, two = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    api.write_cells(one, "Finance", [{"cell": CELL, "value": 100}])
    v = api.commit_sandbox(one)["version"]
    api.write_cells(two, "Finance", [{"cell": CELL, "value": 200}])
    for _ in range(2):  # refused at the first commit, and again after it refreshed
        try:
            api.commit_sandbox(two)
            raise AssertionError("committed over another commit's cell without keep_mine")
        except ApiError as e:
            assert f"1 cell changed by version {v} (sandbox {one})" in e.problem, e.problem
            assert "keep_mine" in e.valid_options
            assert "keep_mine: true" in e.suggestion
    assert api.commit_sandbox(two, keep_mine=True)["version"] == v + 1
    assert api.read_cells("Finance", [CELL])["cells"][0]["value"] == "200.00"

    three, four = api.create_sandbox()["sandbox"], api.create_sandbox()["sandbox"]
    api.write_cells(three, "Finance", [{"cell": CELL, "value": 300}])
    w = api.commit_sandbox(three)["version"]
    api.write_cells(four, "Finance", [{"cell": CELL, "value": 400}])
    done = api.refresh_sandbox(four)
    assert done["conflicts_by_version"] == [{"version": w, "sandbox": three, "cells": 1}]
    assert done["note"].endswith("Committing replaces them only with keep_mine: true."), json.dumps(done)
